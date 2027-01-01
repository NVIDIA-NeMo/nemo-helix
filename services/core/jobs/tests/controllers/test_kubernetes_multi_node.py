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
    MAX_AUTOSCALER_EVENTS,
    DistributedGPUKubernetesJobBackend,
    _leader_completed,
)
from nhx.core.jobs.controllers.backends.registry import BACKEND_LOADERS, BackendKey

KAI_CONFIG = {"scheduler_name": "kai-scheduler", "queue": "team-a", "enable_multi_node_networking": True}
JOB_UID = "job-uid-1"
NODES = 4
PREEMPTIBLE = {"labels": {"kai.scheduler/preemptibility": "preemptible"}}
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


def test_runai_labels_and_profile_labels_reach_the_job_and_its_pods(
    mock_nemo_client, kube, mock_platform_config, test_step_pending
):
    """Run:ai reads `runai/queue`. Any profile label is added as well."""
    metadata = {"labels": {"team": "nlp"}}
    config = {**KAI_CONFIG, "queue_label_key": "runai/queue", "priority_class_name": "build"}
    backend = _backend(
        mock_nemo_client, kube, mock_platform_config, **config, job_metadata=metadata, pod_metadata=metadata
    )

    backend.schedule(_provider(), test_step_pending)

    job = _created_job(backend)
    for labels in (job.metadata.labels, job.spec.template.metadata.labels):
        assert (labels["runai/queue"], labels["priorityClassName"]) == ("team-a", "build")
        assert labels["team"] == "nlp"
        assert "kai.scheduler/queue" not in labels


@pytest.mark.parametrize(
    ("config", "deadline", "expected"),
    [
        (KAI_CONFIG, 0, "non-preemptible"),  # a preemption would fail a step that cannot pause
        (KAI_CONFIG, 600, None),
        ({**KAI_CONFIG, "job_metadata": PREEMPTIBLE, "pod_metadata": PREEMPTIBLE}, 0, "preemptible"),  # profile wins
        ({"scheduler_name": ""}, 0, None),
    ],
)
def test_the_preemptibility_label_follows_whether_the_step_can_pause(
    mock_nemo_client, kube, mock_platform_config, test_step_pending, config, deadline, expected
):
    backend = _backend(mock_nemo_client, kube, mock_platform_config, **config)

    backend.schedule(_provider(num_nodes=1), _preemptible_step(test_step_pending, deadline=deadline))

    job = _created_job(backend)
    for labels in (job.metadata.labels, job.spec.template.metadata.labels):
        assert labels.get("kai.scheduler/preemptibility") == expected


@pytest.mark.parametrize("num_gpus", [0, 2])
def test_indexed_job_sets_gpu_limit_only_for_positive_counts(kai_backend, test_step_pending, num_gpus):
    kai_backend.schedule(_provider(num_gpus=num_gpus), test_step_pending)

    job = _created_job(kai_backend)
    assert job.metadata.annotations["kai.scheduler/batch-min-member"] == str(NODES)
    spec = job.spec
    assert spec.completion_mode == "Indexed"
    assert spec.completions == spec.parallelism == NODES
    task = next(c for c in spec.template.spec.containers if c.name == NEMO_JOB_TASK_CONTAINER_NAME)
    limits = task.resources.limits or {}
    if num_gpus == 0:
        assert "nvidia.com/gpu" not in limits
    else:
        assert int(limits["nvidia.com/gpu"]) == num_gpus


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


def _pod(
    index: int, phase: str, *, unschedulable: str | None = None, exit_code: int = 0, deleting: bool = False
) -> client.V1Pod:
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
            deletion_timestamp=datetime.datetime.now(datetime.timezone.utc) if deleting else None,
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


# --- preemption: the scheduler takes the pods away, and the step pauses to resume later -----------------


def _preemptible_step(step, *, deadline: int = 600, **details):
    step = step.model_copy(deep=True)
    step.step_spec.lifecycle = StepLifecycle(pause_deadline_seconds=deadline)
    step.status_details = details
    return step


def _failed_job(step) -> client.V1Job:
    job = _indexed_job(step)
    job.status = client.V1JobStatus(failed=1, conditions=[client.V1JobCondition(type="Failed", status="True")])
    return job


def _evict_events(kube, step) -> None:
    event = MagicMock(type="Normal", reason="Evict", message="Preempted by a higher priority workload", count=1)
    event.involved_object.name = f"pg-{name_for_step(step)}-uid"
    kube["core_v1"].list_namespaced_event.return_value = MagicMock(items=[event])


@pytest.mark.parametrize("removed", [False, True], ids=["pods deleting", "pod already removed"])
@pytest.mark.parametrize("started", ["active", "pending"], ids=["seen running", "evicted before first sync"])
def test_evicted_pods_pause_the_step_for_automatic_resume(
    cluster, kube, test_step_active, test_step_pending, removed, started
):
    """The Job controller fails the Job when a pod is lost, so the Evict event may be the only evidence left."""
    step = _preemptible_step(test_step_active if started == "active" else test_step_pending)
    _evict_events(kube, step)
    pods, job = (
        ([_pod(1, "Failed", exit_code=137)], _failed_job(step))
        if removed
        else ([_pod(0, "Running", deleting=True)], None)
    )

    update = cluster.sync(step, pods, job)

    assert update.status == HelixJobStatus.PAUSING
    assert (update.status_details["pause_reason"], update.status_details["preemption_count"]) == ("preempted", 1)


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [({"deadline": 0}, "cannot be paused"), ({"preemption_count": 5}, "max_preemptions (5)")],
)
def test_a_preempted_step_that_cannot_resume_fails_naming_the_preemption(cluster, kube, test_step_active, kwargs, why):
    step = _preemptible_step(test_step_active, **kwargs)
    _evict_events(kube, step)

    update = cluster.sync(step, [_pod(0, "Running", deleting=True)])

    assert update.status == HelixJobStatus.ERROR
    assert "preempted" in update.error_details["message"]
    assert why in update.error_details["message"]


def test_pods_stopped_after_a_rank_crashed_are_not_a_preemption(cluster, test_step_active):
    """With backoff_limit 0 the Job controller deletes the sibling ranks, so a deleted pod alone proves nothing."""
    step = _preemptible_step(test_step_active)

    update = cluster.sync(step, [_pod(0, "Running", deleting=True), _pod(1, "Failed", exit_code=1)], _failed_job(step))

    assert update.status == HelixJobStatus.ERROR
    assert "pause_reason" not in update.status_details


def test_a_preemption_is_seen_even_after_a_worker_finished(cluster, kube, test_step_active):
    step = _preemptible_step(test_step_active)
    _evict_events(kube, step)
    job = _indexed_job(step)
    job.status = client.V1JobStatus(active=NODES - 1, succeeded=1, completed_indexes="1")

    update = cluster.sync(step, [_pod(0, "Running", deleting=True)], job)

    assert update.status == HelixJobStatus.PAUSING


@pytest.mark.parametrize(("reason", "paused"), [("preempted", True), (None, False)])
def test_a_killed_task_has_paused_only_when_the_scheduler_preempted_it(cluster, test_step_pausing, reason, paused):
    """The scheduler's SIGKILL leaves exit 137, not 75. Resume still restores the last checkpoint."""
    step = _preemptible_step(test_step_pausing, pause_requested_at=datetime.datetime.now(datetime.UTC).isoformat())
    step.status_details["pause_reason"] = reason

    update = cluster.sync(step, [_pod(1, "Failed", exit_code=137)], _failed_job(step))

    assert (update.status == HelixJobStatus.PAUSED) is paused


def test_the_wait_for_capacity_is_cleared_once_pods_run(cluster, test_step_active):
    step = _preemptible_step(test_step_active, waiting_for_capacity=True, scheduling_message=GANG_MESSAGE)

    update = cluster.sync(step, [_pod(i, "Running") for i in range(NODES)])

    assert update.status == HelixJobStatus.ACTIVE
    assert (update.status_details["waiting_for_capacity"], update.status_details["scheduling_message"]) == (False, None)


def test_the_wait_for_capacity_is_cleared_when_a_waiting_step_is_preempted_and_pauses(cluster, kube, test_step_active):
    step = _preemptible_step(test_step_active, waiting_for_capacity=True, scheduling_message=GANG_MESSAGE)
    _evict_events(kube, step)

    update = cluster.sync(step, [_pod(0, "Running", deleting=True)])

    assert update.status == HelixJobStatus.PAUSING
    assert (update.status_details["waiting_for_capacity"], update.status_details["scheduling_message"]) == (False, None)


def test_the_wait_for_capacity_is_cleared_when_a_waiting_step_finishes_pausing(cluster, test_step_pausing):
    step = _preemptible_step(
        test_step_pausing,
        pause_requested_at=datetime.datetime.now(datetime.UTC).isoformat(),
        waiting_for_capacity=True,
        scheduling_message=GANG_MESSAGE,
    )
    step.status_details["pause_reason"] = "preempted"

    update = cluster.sync(step, [_pod(1, "Failed", exit_code=137)], _failed_job(step))

    assert update.status == HelixJobStatus.PAUSED
    assert (update.status_details["waiting_for_capacity"], update.status_details["scheduling_message"]) == (False, None)


def test_a_step_waiting_for_capacity_shows_the_latest_autoscaler_events_of_its_pods(cluster, kube, test_step_pending):
    """The cluster autoscaler reports on the pod. Nothing on the Job or PodGroup says a scale-up failed."""

    def event(pod, reason, message, second):
        e = MagicMock(type="Warning", reason=reason, message=message, count=1)
        e.first_timestamp = e.last_timestamp = f"2026-12-15 10:00:{second:02d}+00:00"
        e.involved_object.name = pod
        return e

    events = [event("pod-0", "FailedScaleUp", f"stockout {i}", i) for i in range(MAX_AUTOSCALER_EVENTS + 2)]
    events += [event("pod-1", "Scheduled", "assigned", 0), event("other-pod", "FailedScaleUp", "other job", 59)]
    # The API filters by the field selector, so each query returns only the events of the pod it names.
    kube["core_v1"].list_namespaced_event.side_effect = lambda namespace, field_selector="": MagicMock(
        items=[e for e in events if f"involvedObject.name={e.involved_object.name}" in field_selector]
        if "involvedObject.kind=Pod," in field_selector
        else []
    )
    step = _preemptible_step(test_step_pending)

    update = cluster.sync(step, [_pod(i, "Pending", unschedulable=GANG_MESSAGE) for i in range(NODES)])

    shown = [e["message"] for e in update.status_details["events"] if e["reason"] in ("FailedScaleUp", "Scheduled")]
    assert shown == [f"stockout {i}" for i in range(2, MAX_AUTOSCALER_EVENTS + 2)]


def test_a_single_node_step_with_a_priority_class_gets_the_pause_grace_period(
    mock_nemo_client, kube, mock_platform_config, test_step_pending
):
    backend = _backend(mock_nemo_client, kube, mock_platform_config, **KAI_CONFIG, priority_class_name="train")

    backend.schedule(_provider(num_nodes=1), _preemptible_step(test_step_pending, deadline=600))

    assert _created_job(backend).spec.template.spec.termination_grace_period_seconds == 615


@pytest.mark.parametrize(("deadline", "mode", "grace"), [(600, ["pause"], 615), (0, [], None)])
def test_a_pausable_step_under_a_scheduler_holds_sigterm_for_the_pause(
    kai_backend, test_step_pending, deadline, mode, grace
):
    kai_backend.schedule(_provider(num_nodes=1), _preemptible_step(test_step_pending, deadline=deadline))

    spec = _created_job(kai_backend).spec.template.spec
    task = next(c for c in spec.containers if c.name == NEMO_JOB_TASK_CONTAINER_NAME)
    assert [e.value for e in task.env or [] if e.name == "NHX_SIGTERM_MODE"] == mode
    assert spec.termination_grace_period_seconds == grace
