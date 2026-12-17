# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Multi-node GPU jobs on the Kubernetes Job backend: an indexed Job plus a headless Service, gang scheduled by KAI."""

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes import client
from kubernetes.client.rest import ApiException
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.app.constants import (
    JOB_COMPLETION_INDEX_KEY,
    JOB_EXECUTION_PROFILE_LABEL,
    NEMO_JOB_TASK_CONTAINER_NAME,
)
from nhx.core.jobs.app.providers import ComputeResources, ContainerSpec, DistributedGPUExecutionProvider
from nhx.core.jobs.app.schemas import StepLifecycle
from nhx.core.jobs.controllers.backends.exceptions import SchedulingDeferred
from nhx.core.jobs.controllers.backends.kubernetes import KubernetesJobExecutionProfileConfig
from nhx.core.jobs.controllers.backends.kubernetes.common import (
    KubernetesJobStorageConfig,
    common_labels_for_step,
    map_pod_to_pod_status,
    name_for_step,
)
from nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job import (
    DistributedGPUKubernetesJobBackend,
    _leader_completed,
)
from nhx.core.jobs.controllers.backends.registry import BACKEND_LOADERS, BackendKey

KAI_CONFIG = {"scheduler_name": "kai-scheduler", "queue": "team-a", "enable_multi_node_networking": True}
JOB_UID = "job-uid-1"
NODES = 4
KUBE_JOB = "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job"


@pytest.fixture
def kube():
    batch_v1, core_v1 = MagicMock(), MagicMock()
    with (
        patch(f"{KUBE_JOB}.BatchV1Api", return_value=batch_v1),
        patch(f"{KUBE_JOB}.CoreV1Api", return_value=core_v1),
    ):
        yield {"batch_v1": batch_v1, "core_v1": core_v1}


def _backend(mock_nemo_client, kube, mock_platform_config, **config):
    profile = KubernetesJobExecutionProfileConfig(
        namespace="test-namespace", storage=KubernetesJobStorageConfig(pvc_name="job-storage-pvc"), **config
    )
    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.common.load_incluster_config"),
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.common.get_platform_config",
            return_value=mock_platform_config,
        ),
    ):
        backend = DistributedGPUKubernetesJobBackend(mock_nemo_client, profile, profile_name="default")
    backend._batch_v1 = kube["batch_v1"]
    backend._core_v1 = kube["core_v1"]
    # The Job the API returns after create, which owns the Service.
    kube["batch_v1"].create_namespaced_job.return_value = client.V1Job(
        metadata=client.V1ObjectMeta(name="created", uid=JOB_UID, labels={})
    )
    return backend


@pytest.fixture
def kai_backend(mock_nemo_client, kube, mock_platform_config):
    return _backend(mock_nemo_client, kube, mock_platform_config, **KAI_CONFIG)


def _provider(num_nodes: int = NODES, num_gpus: int = 8) -> DistributedGPUExecutionProvider:
    return DistributedGPUExecutionProvider(
        container=ContainerSpec(image="trainer:1", command=["python", "train.py"]),
        resources=ComputeResources(num_nodes=num_nodes, num_gpus=num_gpus),
    )


def _created_job(backend) -> client.V1Job:
    return backend._batch_v1.create_namespaced_job.call_args.kwargs["body"]


def test_registry_runs_gpu_distributed_on_the_distributed_kubernetes_backend():
    assert BACKEND_LOADERS[BackendKey("gpu_distributed", "kubernetes_job")]() is DistributedGPUKubernetesJobBackend


# --- scheduling ---------------------------------------------------------------------------------
# A running multi-node job (gang, rendezvous env, headless Service, leader completion) is covered by
# e2e/test_jobs_kai_scheduler.py, and waiting for capacity by the kai-autoscaling test.


def test_training_code_reads_the_rendezvous_env_the_job_sets():
    for module in ("nhx.rl.tasks.training.distributed", "nhx.automodel.tasks.training.distributed"):
        training = pytest.importorskip(module)
        assert (training.RANK_ENVVAR, training.WORLD_SIZE_ENVVAR) == ("RANK", "WORLD_SIZE")


def test_single_node_step_is_a_plain_job(kai_backend, test_step_pending):
    kai_backend.schedule(_provider(num_nodes=1), test_step_pending)

    assert _created_job(kai_backend).spec.completion_mode is None
    kai_backend._core_v1.create_namespaced_service.assert_not_called()


def test_a_job_that_asks_for_no_gpus_gets_none(kai_backend, test_step_pending):
    kai_backend.schedule(_provider(num_gpus=0), test_step_pending)

    task = next(
        c for c in _created_job(kai_backend).spec.template.spec.containers if c.name == NEMO_JOB_TASK_CONTAINER_NAME
    )
    assert int(task.resources.limits.get("nvidia.com/gpu", 0)) == 0


def test_job_name_must_leave_room_for_the_pod_index(kai_backend, test_step_pending):
    step = test_step_pending.model_copy(update={"id": "s" * 70})

    with pytest.raises(ValueError, match="too long"):
        kai_backend.schedule(_provider(), step)

    kai_backend._batch_v1.create_namespaced_job.assert_not_called()


@pytest.mark.parametrize(
    ("status", "raises"),
    [(500, ApiException), (409, SchedulingDeferred)],  # 409: the previous Service is still being deleted
)
def test_job_is_deleted_when_its_service_cannot_be_created(kai_backend, test_step_pending, status, raises):
    kai_backend._core_v1.create_namespaced_service.side_effect = ApiException(status=status)
    created = kai_backend._batch_v1.create_namespaced_job.return_value

    with patch.object(kai_backend, "terminate_job") as terminate, pytest.raises(raises):
        kai_backend.schedule(_provider(), test_step_pending)

    terminate.assert_called_once_with(created)


# --- status: a fake cluster drives sync() ------------------------------------------------------------


def _pod(index: int, phase: str, *, unschedulable: str | None = None, exit_code: int = 0) -> client.V1Pod:
    """A pod of the indexed Job. Kubernetes 1.28+ sets the index as a label, older versions as an annotation."""
    source = {JOB_COMPLETION_INDEX_KEY: str(index)}
    state = {
        "Running": client.V1ContainerState(running=client.V1ContainerStateRunning()),
        "Succeeded": client.V1ContainerState(terminated=client.V1ContainerStateTerminated(exit_code=0)),
        "Failed": client.V1ContainerState(terminated=client.V1ContainerStateTerminated(exit_code=exit_code)),
    }.get(phase)
    condition = client.V1PodCondition(
        type="PodScheduled", status="False", reason="Unschedulable", message=unschedulable
    )
    return client.V1Pod(
        metadata=client.V1ObjectMeta(
            name=f"pod-{index}",
            namespace="test-namespace",
            uid=f"uid-{index}",
            **{"labels" if index % 2 == 0 else "annotations": source},
        ),
        status=client.V1PodStatus(
            phase=phase,
            conditions=[condition] if unschedulable else None,
            container_statuses=[
                client.V1ContainerStatus(
                    name=NEMO_JOB_TASK_CONTAINER_NAME,
                    image="trainer:1",
                    image_id="sha256:trainer",
                    ready=phase == "Running",
                    restart_count=0,
                    state=state,
                )
            ]
            if state
            else None,
        ),
    )


def _indexed_job(step) -> client.V1Job:
    return client.V1Job(
        metadata=client.V1ObjectMeta(
            name=name_for_step(step),
            namespace="test-namespace",
            labels={**common_labels_for_step(step), JOB_EXECUTION_PROFILE_LABEL: "default"},
        ),
        spec=client.V1JobSpec(
            template=client.V1PodTemplateSpec(spec=client.V1PodSpec(containers=[])),
            completions=NODES,
            parallelism=NODES,
            completion_mode="Indexed",
        ),
        status=client.V1JobStatus(active=NODES),
    )


@pytest.fixture
def cluster(kai_backend, kube):
    """``cluster.sync(step, pods)`` runs the backend against a Job and pods the cluster would report."""
    kube["core_v1"].list_namespaced_event.return_value = MagicMock(items=[])

    def sync(step, pods, job=None):
        kube["batch_v1"].read_namespaced_job.return_value = job or _indexed_job(step)
        kube["core_v1"].list_namespaced_pod.return_value = MagicMock(items=pods)
        return kai_backend.sync(step)

    with (
        patch(f"{KUBE_JOB}.update_all_tasks", return_value=False),
        patch.object(kai_backend, "terminate_job") as terminate,
    ):
        yield SimpleNamespace(sync=sync, terminate=terminate)


GANG_MESSAGE = "Resources were found for 0 pods while 4 are required for gang scheduling."


@pytest.mark.parametrize(
    ("pods", "expected"),
    [
        ([_pod(0, "Running"), _pod(1, "Running"), _pod(2, "Running"), _pod(3, "Pending")], HelixJobStatus.PENDING),
        ([_pod(0, "Running"), _pod(1, "Failed", exit_code=1)], HelixJobStatus.ERROR),
        # A worker finishing first is not the end; only the leader (index 0) ends the step.
        ([_pod(0, "Running"), _pod(1, "Succeeded"), _pod(2, "Running"), _pod(3, "Running")], HelixJobStatus.ACTIVE),
    ],
)
def test_step_status_follows_every_node(cluster, test_step_active, pods, expected):
    assert cluster.sync(test_step_active, pods).status == expected


@pytest.mark.parametrize(
    ("completed_indexes", "expected"),
    [
        ("0", True),
        ("0-2", True),
        ("0,2-3", True),
        ("1-3", False),  # workers only
        ("2", False),
        ("", False),
        (None, False),
    ],
)
def test_only_the_leader_index_counts_as_leader_completion(test_step_active, completed_indexes, expected):
    job = _indexed_job(test_step_active)
    job.status = client.V1JobStatus(active=NODES - 1, completed_indexes=completed_indexes)

    assert _leader_completed(job) is expected


def test_single_node_job_is_never_a_finished_leader(test_step_active):
    job = _indexed_job(test_step_active)
    job.spec.completions, job.spec.completion_mode = 1, "NonIndexed"
    job.status = client.V1JobStatus(succeeded=1, completed_indexes="0")

    assert _leader_completed(job) is False


@pytest.mark.parametrize("deadline", ["active_ttl", "staleness"])
def test_a_step_whose_leader_succeeded_completes_even_after_a_timeout_passed(
    kai_backend, cluster, test_step_active, deadline
):
    """The reconciler can reach the step after its deadline. The leader's success must not become a timeout error."""
    step = test_step_active.model_copy(deep=True)
    step.created_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
    step.updated_at = step.created_at
    if deadline == "active_ttl":
        kai_backend._execution_profile_config = kai_backend._execution_profile_config.model_copy(
            update={"ttl_seconds_active": 60}
        )
    else:
        step.step_spec.lifecycle = StepLifecycle(staleness_timeout_seconds=60)
    job = _indexed_job(step)
    job.status = client.V1JobStatus(active=NODES - 1, succeeded=1, completed_indexes="0")
    pods = [_pod(0, "Succeeded")] + [_pod(i, "Running") for i in range(1, NODES)]

    with patch.object(kai_backend, "check_step_is_stale", return_value=True):
        update = cluster.sync(step, pods, job)

    assert update.status == HelixJobStatus.COMPLETED


def test_a_step_with_only_a_succeeded_worker_still_times_out(kai_backend, cluster, test_step_active):
    step = test_step_active.model_copy(deep=True)
    step.created_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
    kai_backend._execution_profile_config = kai_backend._execution_profile_config.model_copy(
        update={"ttl_seconds_active": 60}
    )
    job = _indexed_job(step)
    job.status = client.V1JobStatus(active=NODES - 1, succeeded=1, completed_indexes="1")
    pods = [_pod(0, "Running"), _pod(1, "Succeeded")] + [_pod(i, "Running") for i in range(2, NODES)]

    assert cluster.sync(step, pods, job).status == HelixJobStatus.ERROR


def test_pause_is_recognized_from_the_one_pod_left_after_the_siblings_were_stopped(cluster, test_step_pausing):
    """When a rank exits 75 the Job controller stops and deletes the others, so only one failed pod remains."""
    step = test_step_pausing.model_copy(deep=True)
    step.status_details = {"pause_requested_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    step.step_spec.lifecycle = StepLifecycle(pause_deadline_seconds=3600)
    job = _indexed_job(step)
    job.status = client.V1JobStatus(failed=1, conditions=[client.V1JobCondition(type="Failed", status="True")])

    update = cluster.sync(step, [_pod(1, "Failed", exit_code=75)], job)

    assert update.status == HelixJobStatus.PAUSED
    cluster.terminate.assert_called_once_with(job)


@pytest.mark.parametrize(
    ("succeeded", "completed_indexes", "step_is_terminal", "deleted"),
    [
        (1, "0", True, True),  # the leader finished and COMPLETED is stored: stop the waiting workers
        (1, "0", False, False),  # the status write has not landed: keep the Job so the next sync retries it
        (None, None, True, False),  # nothing finished: not even a lookup
        (1, "2", True, False),  # a worker finished, not the leader: the step is still running
    ],
)
def test_job_with_waiting_workers_is_deleted_only_after_the_step_is_stored_as_terminal(
    kai_backend, test_step_active, succeeded, completed_indexes, step_is_terminal, deleted
):
    job = _indexed_job(test_step_active)
    job.status = client.V1JobStatus(active=NODES - 1, succeeded=succeeded, completed_indexes=completed_indexes)

    with (
        patch.object(kai_backend, "get_kubernetes_job_list_by_labels", return_value=[job]),
        patch.object(kai_backend, "cancelled_step_workloads", return_value=[]),
        patch.object(kai_backend, "check_step_is_terminal", return_value=step_is_terminal) as terminal,
        patch.object(kai_backend, "terminate_job") as terminate,
    ):
        kai_backend.cleanup_steps()

    assert terminate.called == deleted
    assert terminal.called == (completed_indexes is not None and "0" in completed_indexes.split(","))


def _cleanup(backend, jobs, *, pods=(), terminal=True):
    """Run one cleanup pass over ``jobs`` and return what it did, in order."""
    calls: list[str] = []
    with (
        patch.object(backend, "get_kubernetes_job_list_by_labels", return_value=list(jobs)),
        patch.object(backend, "cancelled_step_workloads", return_value=[]),
        patch.object(backend, "check_step_is_terminal", return_value=terminal),
        patch.object(backend, "check_job_persistent_storage_cleanup_allowed", return_value=True),
        patch(f"{KUBE_JOB}.list_pod_status", return_value=[map_pod_to_pod_status(p) for p in pods]),
        patch.object(backend, "suspend_job", side_effect=lambda job: calls.append(f"suspend {job.metadata.name}")),
        patch(f"{KUBE_JOB}.cleanup_workload_persistent_storage", side_effect=lambda **_: calls.append("storage")),
        patch.object(backend, "terminate_job", side_effect=lambda job: calls.append(f"delete {job.metadata.name}")),
    ):
        backend.cleanup_steps()
    return calls


@pytest.fixture
def immediate_cleanup(kai_backend):
    kai_backend._execution_profile_config = kai_backend._execution_profile_config.model_copy(
        update={"cleanup_completed_jobs_immediately": True}
    )


def _leader_done_job(step) -> client.V1Job:
    job = _indexed_job(step)
    job.status = client.V1JobStatus(active=NODES - 1, succeeded=1, completed_indexes="0")
    return job


@pytest.mark.parametrize(
    ("phases", "expected"),
    [
        # Ranks still hold the volume: stop them and look again on the next pass.
        (["Running", "Running"], ["suspend {name}"]),
        (["Running", "Succeeded"], ["suspend {name}"]),
        # Every rank has stopped: clean the volume, then delete the Job.
        (["Succeeded", "Failed"], ["storage", "delete {name}"]),
        ([], ["storage", "delete {name}"]),
    ],
)
def test_storage_of_a_finished_leader_job_is_cleaned_only_after_its_ranks_stop(
    kai_backend, immediate_cleanup, test_step_active, phases, expected
):
    job = _leader_done_job(test_step_active)
    pods = [_pod(i, phase) for i, phase in enumerate(phases)]

    calls = _cleanup(kai_backend, [job], pods=pods)

    assert calls == [c.format(name=job.metadata.name) for c in expected]


def test_a_job_that_is_already_suspended_is_not_suspended_again(kai_backend, immediate_cleanup, test_step_active):
    job = _leader_done_job(test_step_active)
    job.spec.suspend = True

    assert _cleanup(kai_backend, [job], pods=[_pod(1, "Running")]) == []


def test_one_failed_lookup_does_not_stop_the_cleanup_pass(kai_backend, immediate_cleanup, test_step_active):
    broken, done = _leader_done_job(test_step_active), _leader_done_job(test_step_active)
    broken.metadata.name = "broken"
    calls: list[str] = []

    with (
        patch.object(kai_backend, "get_kubernetes_job_list_by_labels", return_value=[broken, done]),
        patch.object(kai_backend, "cancelled_step_workloads", return_value=[]),
        patch.object(kai_backend, "check_step_is_terminal", side_effect=[RuntimeError("API down"), True]),
        patch.object(kai_backend, "terminate_job", side_effect=lambda job: calls.append(job.metadata.name)),
    ):
        kai_backend.cleanup_steps()

    assert calls == [name_for_step(test_step_active)]


def test_a_job_of_another_profile_is_left_alone(kai_backend, immediate_cleanup, test_step_active):
    job = _leader_done_job(test_step_active)
    job.metadata.labels[JOB_EXECUTION_PROFILE_LABEL] = "other-profile"

    assert _cleanup(kai_backend, [job]) == []


@pytest.mark.parametrize(
    ("capacity_ttl", "waited", "phase", "expected"),
    [
        (None, 5000, "Pending", "reaching max TTL of 1800 seconds"),
        (7200, 5000, "Pending", None),
        (7200, 9000, "Pending", f"7200 seconds waiting for cluster capacity: {GANG_MESSAGE}"),
        (7200, 60, "Pending", None),
        # The nodes arrived: the gang is up but the step is still stored as pending, and must not time out.
        (7200, 5000, "Running", None),
    ],
)
def test_a_step_waiting_for_nodes_gets_the_capacity_ttl(
    kai_backend, cluster, test_step_pending, capacity_ttl, waited, phase, expected
):
    kai_backend._execution_profile_config = kai_backend._execution_profile_config.model_copy(
        update={"ttl_seconds_before_active": 1800, "ttl_seconds_waiting_for_capacity": capacity_ttl}
    )
    step = test_step_pending.model_copy(deep=True)
    step.created_at = step.updated_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        seconds=waited
    )
    unschedulable = GANG_MESSAGE if phase == "Pending" else None

    update = cluster.sync(step, [_pod(i, phase, unschedulable=unschedulable) for i in range(NODES)])

    if expected is None:
        assert update.status != HelixJobStatus.ERROR
    else:
        assert update.status == HelixJobStatus.ERROR
        assert expected in update.error_details["message"]


@pytest.mark.parametrize("policy", [None, "Failed"])
def test_opt_in_waits_for_terminated_pod_before_replacement(kai_backend, test_step_pending, policy):
    kai_backend._execution_profile_config = kai_backend._execution_profile_config.model_copy(
        update={"pod_replacement_policy": policy}
    )
    kai_backend.schedule(_provider(num_nodes=1), test_step_pending)
    spec = _created_job(kai_backend).spec
    assert spec.backoff_limit == 0
    assert spec.pod_replacement_policy == policy
