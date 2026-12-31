# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from collections.abc import Callable
from typing import Generic, TypeVar

from kubernetes import client
from kubernetes.client import BatchV1Api, CoreV1Api, NetworkingV1Api
from kubernetes.client.models import V1Job, V1JobCondition, V1JobStatus
from kubernetes.client.rest import ApiException
from nemo_helix_plugin.jobs.constants import PAUSE_EXIT_CODE, SIGTERM_MODE_ENVVAR, SIGTERM_MODE_PAUSE
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext
from nhx.common.auth import get_workload_delegation_audience
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.app.constants import (
    JOB_ATTEMPT_ID_LABEL,
    JOB_COMPLETION_INDEX_KEY,
    JOB_EXECUTION_BACKEND_LABEL,
    JOB_EXECUTION_PROFILE_LABEL,
    JOB_ID_LABEL,
    JOB_MANAGED_BY_JOBS_CONTROLLER,
    JOB_MANAGED_BY_LABEL,
    JOB_MULTINODE_NETWORKING_ANNOTATION,
    JOB_NAME_LABEL,
    JOB_NUM_NODES_ANNOTATION,
    JOB_STEP_ID_LABEL,
    JOB_STEP_NAME_LABEL,
    JOB_TYPE_JOB,
    JOB_TYPE_LABEL,
    JOB_UID_LABEL,
    JOB_USES_PERSISTENT_STORAGE_LABEL,
    JOB_WORKSPACE_ID_LABEL,
    KAI_BATCH_MIN_MEMBER_ANNOTATION,
    KAI_NON_PREEMPTIBLE,
    KAI_POD_GROUP_API_VERSION,
    KAI_PREEMPTIBILITY_LABEL,
    KAI_PRIORITY_CLASS_LABEL,
    KUBE_JOB_SELECTOR_LABELS,
    MULTI_NODE_MASTER_PORT,
    NEMO_JOB_TASK_CONTAINER_NAME,
    PAUSE_REASON,
    PAUSE_REASON_PREEMPTED,
    PREEMPTION_COUNT,
)
from nhx.core.jobs.app.lifecycle import (
    configured_pause_deadline_seconds,
    describe_paused_exit,
    image_digest_updates,
    pause_deadline_exceeded,
)
from nhx.core.jobs.app.providers import (
    ComputeResources,
    ContainerSpec,
    CPUExecutionProvider,
    DistributedGPUExecutionProvider,
    ExecutionProviderT,
    GPUExecutionProvider,
)
from nhx.core.jobs.controllers.backends.base import (
    JobBackend,
    JobUpdate,
    require_staleness_timeout_seconds,
    staleness_error_message,
    step_ttl_seconds_active,
)
from nhx.core.jobs.controllers.backends.exceptions import SchedulingDeferred
from nhx.core.jobs.controllers.backends.kubernetes.common import (
    OWNER_ID_LABEL,
    UNSTARTED_PAUSE_MESSAGE,
    PodStatus,
    adopt_step_network_policy,
    aggregate_pod_statuses_for_job_step,
    build_event_field_selector,
    build_metadata,
    classify_task_containers,
    cleanup_workload_persistent_storage,
    common_labels_for_step,
    create_configmap,
    create_pod_template_spec,
    create_step_network_policy,
    delete_configmap,
    delete_step_network_policy,
    first_task_image_id,
    get_namespace_from_environment,
    image_pull_backoff_failure,
    last_task_exit_time,
    list_pod_status,
    list_pods_by_labels,
    load_kubernetes_config,
    name_for_step,
    reclaim_job_persistent_storage,
    step_pods_have_started,
    task_never_started,
    update_all_tasks,
    update_tasks_with_pause_outcome,
)
from nhx.core.jobs.controllers.backends.kubernetes.configmaps import StepConfigMapSweeper, adopt_step_configmap
from nhx.core.jobs.controllers.backends.kubernetes.profiles import KubernetesJobExecutionProfileConfig
from nhx.core.jobs.controllers.backends.kubernetes.workload_delegations import (
    KubernetesPodBoundWorkloadDelegationManager,
    KubernetesPodBoundWorkloadDelegationTarget,
)
from nhx.core.jobs.controllers.backends.workload_tokens import (
    create_authenticated_workload_delegation_store,
)

logger = logging.getLogger(__name__)

ProviderT = TypeVar("ProviderT", bound=ExecutionProviderT)
KubernetesEventDetails = dict[str, object]
KubernetesStatusDetails = dict[str, object]


class KubernetesJobBackend(JobBackend[ProviderT, KubernetesJobExecutionProfileConfig], Generic[ProviderT]):
    """Kubernetes backend for running jobs as Kubernetes Jobs."""

    BACKEND_NAME: str = "kubernetes_job"

    def init(self) -> None:
        """Initialize Kubernetes client and determine namespace."""
        load_kubernetes_config()
        self._batch_v1 = BatchV1Api()
        self._core_v1 = CoreV1Api()
        self._networking_v1 = NetworkingV1Api()
        self.namespace = self._execution_profile_config.namespace or get_namespace_from_environment()
        self._configmap_sweeper = StepConfigMapSweeper(
            self._core_v1,
            self._batch_v1,
            self.namespace,
            self.check_step_is_terminal,
        )
        self._workload_delegation_store = create_authenticated_workload_delegation_store(self._nemo_client)
        self._workload_delegations = KubernetesPodBoundWorkloadDelegationManager(
            core_v1=self._core_v1,
            namespace=self.namespace,
            ttl_seconds_active=lambda step: step_ttl_seconds_active(
                step, self._execution_profile_config.ttl_seconds_active
            ),
            workload_audience=get_workload_delegation_audience,
            register_workload_delegation=self._workload_delegation_store.register,
            revoke_workload_delegation=self._workload_delegation_store.revoke,
        )

    def shutdown(self):
        self._batch_v1.api_client.close()
        self._core_v1.api_client.close()
        self._networking_v1.api_client.close()
        return

    def _workload_delegation_target_for_job(self, job: V1Job) -> KubernetesPodBoundWorkloadDelegationTarget | None:
        metadata = job.metadata
        if metadata is None:
            logger.warning("Skipping Kubernetes workload delegation reconciliation for job with missing metadata")
            return None
        job_name = metadata.name
        if not isinstance(job_name, str) or not job_name:
            logger.warning("Skipping Kubernetes workload delegation reconciliation for job with missing name")
            return None
        namespace = metadata.namespace or self.namespace
        service_account_name = self._execution_profile_config.service_account_name
        if job.spec and job.spec.template and job.spec.template.spec:
            service_account_name = job.spec.template.spec.service_account_name or service_account_name
        return KubernetesPodBoundWorkloadDelegationTarget(
            namespace=namespace,
            name=job_name,
            labels=metadata.labels or {},
            service_account_name=service_account_name,
        )

    def _ensure_initial_workload_delegation(self, step: HelixJobStepWithContext, job: V1Job) -> None:
        if not self._workload_delegations.should_manage_step(step):
            return
        target = self._workload_delegation_target_for_job(job)
        if target is None:
            return
        try:
            registered = self._workload_delegations.ensure_for_target_after_initial_pod_wait(step, target)
        except Exception:
            logger.exception(
                "Failed initial Kubernetes workload delegation reconciliation; will retry on next sync",
                extra={"job_name": target.name, "namespace": target.namespace},
            )
            return
        if not registered:
            logger.warning(
                "Kubernetes workload delegation was not registered during initial pod wait",
                extra={"job_name": target.name, "namespace": target.namespace},
            )

    def get_job_by_name(self, name: str) -> V1Job | None:
        """Return the Kubernetes Job, or ``None`` only when Kubernetes reports it does not exist.

        Other lookup errors are raised: callers act on a missing Job, for example by
        marking a pausing step paused, so an unknown state must not look like one.
        """
        try:
            return self._batch_v1.read_namespaced_job(name=name, namespace=self.namespace)
        except client.ApiException as e:
            if e.status == 404:
                return None
            logger.exception(
                "Error API fetching Kubernetes Job by name", extra={"job_name": name, "namespace": self.namespace}
            )
            raise
        except Exception:
            logger.exception(
                "Error fetching Kubernetes Job by name", extra={"job_name": name, "namespace": self.namespace}
            )
            raise

    def get_kubernetes_job_list_by_labels(self, labels: dict[str, str]) -> list[V1Job]:
        label_selector = ",".join([f"{k}={v}" for k, v in labels.items()])
        try:
            job_list = self._batch_v1.list_namespaced_job(namespace=self.namespace, label_selector=label_selector)
            return job_list.items
        except client.ApiException:
            logger.exception("Error API fetching jobs")
        except Exception:
            logger.exception("Error fetching jobs")
        return []

    def schedule_job(
        self,
        container: ContainerSpec,
        step: HelixJobStepWithContext,
        num_gpus=None,
        executor_resources: ComputeResources | None = None,
        num_nodes: int = 1,
    ) -> JobUpdate:
        """Schedule a job as a Kubernetes Job.

        With ``num_nodes > 1`` the Job is an indexed Job with one pod per node, plus a headless
        Service so the pods can reach the leader (index 0) by name.
        """

        job_name = name_for_step(step)
        multi_node = num_nodes > 1
        # Pod hostnames are <job name>-<index>, and a hostname is a DNS label.
        if multi_node and len(f"{job_name}-{num_nodes - 1}") > 63:
            raise ValueError(f"Job name '{job_name}' is too long for a {num_nodes}-node job")

        # A paused step normally has no Kubernetes Job: the Job is deleted when the step
        # reaches paused, so resume creates a new one.
        if step.status == HelixJobStatus.RESUMING:
            try:
                k8s_job: V1Job | None = self.get_job_by_name(job_name)
            except Exception as exc:
                raise SchedulingDeferred(f"Could not check for the previous Kubernetes Job '{job_name}'") from exc
            if k8s_job is not None and k8s_job.spec is not None and k8s_job.spec.suspend:
                # Jobs paused before cooperative pause left a suspended Job object.
                self.resume_job(k8s_job)
                return JobUpdate(
                    status=HelixJobStatus.PENDING,
                    status_details={"message": "Job resumed with Kubernetes Job backend"},
                )
            if k8s_job is not None:
                # A finished Job cannot run again. The new Job has the same name, so creating it
                # before the old one is gone fails with 409. Delete it and retry on a later tick.
                if k8s_job.metadata is None or k8s_job.metadata.deletion_timestamp is None:
                    logger.info(
                        "Removing finished Kubernetes job before scheduling the step again",
                        extra={"job_name": job_name, "namespace": self.namespace},
                    )
                    self.terminate_job(k8s_job)
                raise SchedulingDeferred(f"Waiting for the previous Kubernetes Job '{job_name}' to be deleted")
            logger.info(
                "Kubernetes job not found for step, creating a new Kubernetes job",
                extra={"job_name": job_name, "namespace": self.namespace},
            )

        # Create a configmap storing the job's step config
        configmap_name = create_configmap(
            core_v1=self._core_v1,
            namespace=self.namespace,
            step=step,
        )
        network_policy_name = (
            create_step_network_policy(self._networking_v1, self.namespace, step)
            if self._execution_profile_config.step_network_policies_enabled
            else None
        )

        # Otherwise, create a new job
        common_labels = common_labels_for_step(step)
        common_labels[JOB_EXECUTION_BACKEND_LABEL] = self.BACKEND_NAME
        common_labels[JOB_EXECUTION_PROFILE_LABEL] = self._profile_name
        # Peers are admitted by this, not the job name (see build_step_network_policy).
        if step.job_id:
            common_labels[JOB_UID_LABEL] = step.job_id
        if self._execution_profile_config.queue:
            common_labels[self._execution_profile_config.queue_label_key] = self._execution_profile_config.queue
        if self._execution_profile_config.priority_class_name:
            common_labels[KAI_PRIORITY_CLASS_LABEL] = self._execution_profile_config.priority_class_name
        # A preemption fails a step that cannot pause, so keep it non-preemptible. Profile labels override.
        if self._execution_profile_config.scheduler_name and configured_pause_deadline_seconds(step) <= 0:
            common_labels[KAI_PREEMPTIBILITY_LABEL] = KAI_NON_PREEMPTIBLE
        pod_template = create_pod_template_spec(
            step,
            self.namespace,
            container,
            common_labels,
            self.get_secrets_environment_variable_for_injection(step),
            configmap_name,
            self._execution_profile_config,
            self._core_v1,
            num_gpus=num_gpus,
            executor_resources=executor_resources,
        )

        # Create job spec
        job_spec = client.V1JobSpec(
            template=pod_template,
            backoff_limit=0,  # Don't restart failed jobs
            ttl_seconds_after_finished=self._execution_profile_config.ttl_seconds_after_finished,
        )

        # Create the job metadata
        job_metadata = build_metadata(
            labels=common_labels,
            metadata=self._execution_profile_config.job_metadata,
        )
        job_metadata.name = job_name
        job_metadata.labels.pop(OWNER_ID_LABEL, None)
        if step.job_id is not None:
            job_metadata.labels[OWNER_ID_LABEL] = step.job_id

        if multi_node:
            # One pod per node, indexed 0..n-1 (0 is the leader). backoff_limit=0 makes a failed pod fail
            # the Job, and the Job controller then stops the other pods.
            job_spec.completions = num_nodes
            job_spec.parallelism = num_nodes
            job_spec.completion_mode = "Indexed"
            job_metadata.annotations = {
                **(job_metadata.annotations or {}),
                JOB_NUM_NODES_ANNOTATION: str(num_nodes),
                # KAI gangs a batch/v1 Job at size 1 unless told otherwise. Other schedulers ignore this.
                KAI_BATCH_MIN_MEMBER_ANNOTATION: str(num_nodes),
            }

            pod_spec = pod_template.spec
            pod_spec.subdomain = job_name  # the headless Service, so <job>-<index>.<job> resolves
            pod_annotations = {**(pod_template.metadata.annotations or {}), JOB_NUM_NODES_ANNOTATION: str(num_nodes)}
            if self._execution_profile_config.enable_multi_node_networking:
                pod_annotations[JOB_MULTINODE_NETWORKING_ANNOTATION] = "true"
            pod_template.metadata.annotations = pod_annotations
            rendezvous_env = [
                client.V1EnvVar(
                    name="RANK",
                    value_from=client.V1EnvVarSource(
                        field_ref=client.V1ObjectFieldSelector(
                            field_path=f"metadata.annotations['{JOB_COMPLETION_INDEX_KEY}']"
                        )
                    ),
                ),
                client.V1EnvVar(name="WORLD_SIZE", value=str(num_nodes)),
                client.V1EnvVar(name="MASTER_ADDR", value=f"{job_name}-0.{job_name}.{self.namespace}.svc"),
                client.V1EnvVar(name="MASTER_PORT", value=str(MULTI_NODE_MASTER_PORT)),
            ]
            for container in pod_spec.containers:
                if container.name == NEMO_JOB_TASK_CONTAINER_NAME:
                    container.env = [*(container.env or []), *rendezvous_env]
        # Time to finish saving before SIGKILL when a rank pauses or the scheduler preempts. A single-node Job only
        # needs it when a scheduler can preempt it. NVIDIA Run:ai can whatever the priority class.
        pause_deadline = configured_pause_deadline_seconds(step)
        preemptible_scheduler = bool(self._execution_profile_config.scheduler_name)
        if pause_deadline > 0 and (
            multi_node or self._execution_profile_config.priority_class_name or preemptible_scheduler
        ):
            pod_template.spec.termination_grace_period_seconds = pause_deadline + 15
        # Hold the scheduler's SIGTERM for a pause (see SIGTERM_MODE_ENVVAR).
        if pause_deadline > 0 and preemptible_scheduler:
            for container in pod_template.spec.containers:
                if container.name == NEMO_JOB_TASK_CONTAINER_NAME:
                    container.env = [
                        *(container.env or []),
                        client.V1EnvVar(name=SIGTERM_MODE_ENVVAR, value=SIGTERM_MODE_PAUSE),
                    ]

        # Create job object
        k8s_job = client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=job_metadata,
            spec=job_spec,
        )

        try:
            created = self._batch_v1.create_namespaced_job(namespace=self.namespace, body=k8s_job)
        except ApiException:
            logger.exception(
                "Failed to create Kubernetes job", extra={"job_name": job_name, "namespace": self.namespace}
            )
            try:
                self._delete_step_network_policy(network_policy_name)
            except Exception:
                logger.exception(
                    "Failed to delete step NetworkPolicy after Kubernetes job creation failed",
                    extra={"network_policy": network_policy_name, "namespace": self.namespace},
                )
            raise
        logger.info("Scheduled job step with Kubernetes job", extra={"job_name": job_name, "namespace": self.namespace})
        if multi_node:
            # The Service lets ranks reach the leader by name. It is owned by the Job, so deleting the Job
            # deletes it, and it publishes not-ready addresses so workers can resolve a leader that is
            # still starting.
            service = client.V1Service(
                metadata=client.V1ObjectMeta(
                    name=job_name,
                    labels=common_labels,
                    owner_references=[
                        client.V1OwnerReference(
                            api_version="batch/v1", kind="Job", name=job_name, uid=created.metadata.uid
                        )
                    ],
                ),
                spec=client.V1ServiceSpec(
                    cluster_ip="None",
                    publish_not_ready_addresses=True,
                    selector={JOB_NAME_LABEL: job_name},
                    ports=[client.V1ServicePort(name="rendezvous", port=MULTI_NODE_MASTER_PORT)],
                ),
            )
            try:
                self._core_v1.create_namespaced_service(namespace=self.namespace, body=service)
            except Exception as exc:
                # Without its Service the ranks cannot find the leader. Delete the Job so a retry starts clean.
                self.terminate_job(created)
                if isinstance(exc, ApiException) and exc.status == 409:
                    # The previous Job's Service is still being deleted, so try again on a later tick.
                    raise SchedulingDeferred(f"Waiting for the previous Service '{job_name}' to be deleted") from exc
                raise
        adopt_step_configmap(
            self._core_v1,
            self.namespace,
            configmap_name,
            client.V1OwnerReference(api_version="batch/v1", kind="Job", name=job_name, uid=created.metadata.uid),
        )
        if network_policy_name and created.metadata and created.metadata.uid:
            adopt_step_network_policy(
                self._networking_v1,
                self.namespace,
                network_policy_name,
                client.V1OwnerReference(api_version="batch/v1", kind="Job", name=job_name, uid=created.metadata.uid),
            )
        self._ensure_initial_workload_delegation(step, k8s_job)

        return JobUpdate(
            status=HelixJobStatus.PENDING,
            status_details={"message": "Job scheduled with Kubernetes Job backend"},
        )

    def get_kai_pod_group_events(self, job: V1Job) -> list[KubernetesEventDetails]:
        """Get events of the KAI PodGroup of the Job's pods, ``pg-<job>-<uid>`` (a resumed step reuses the name only)."""
        try:
            events = self._core_v1.list_namespaced_event(
                namespace=self.namespace,
                field_selector=build_event_field_selector(kind="PodGroup", api_version=KAI_POD_GROUP_API_VERSION),
            )
        except ApiException:
            logger.exception("Failed to get events for KAI PodGroups")
            return []
        return [
            {
                "type": event.type,
                "reason": event.reason,
                "message": event.message,
                "first_timestamp": str(event.first_timestamp),
                "last_timestamp": str(event.last_timestamp),
                "count": event.count,
            }
            for event in events.items
            if event.involved_object.name.startswith(f"pg-{job.metadata.name}-{job.metadata.uid or ''}")
        ]

    def get_autoscaler_pod_events(self, step: HelixJobStepWithContext, job: V1Job) -> list[KubernetesEventDetails]:
        """Get the node autoscaler's latest scale-up events on the Job's pods.

        A step waits for capacity while the autoscaler adds nodes. When it cannot (a quota, a stockout, limits that
        are too small), its only report is a ``FailedScaleUp`` or ``NotTriggerScaleUp`` event on the pod, which is
        not an event of the Job or the PodGroup.
        """
        pod_names = {pod.metadata.name for pod in _pods_for_job(self._core_v1, job, step) if pod.metadata is not None}
        if not pod_names:
            return []
        selected = []
        for pod_name in sorted(pod_names):
            try:
                events = self._core_v1.list_namespaced_event(
                    namespace=self.namespace,
                    field_selector=build_event_field_selector(kind="Pod", api_version="v1", name=pod_name),
                )
            except ApiException:
                logger.exception("Failed to get autoscaler events for pod %s of a Kubernetes Job", pod_name)
                continue
            selected.extend(
                {
                    "type": event.type,
                    "reason": event.reason,
                    "message": event.message,
                    "first_timestamp": str(event.first_timestamp),
                    "last_timestamp": str(event.last_timestamp),
                    "count": event.count,
                }
                for event in events.items
                if event.reason in AUTOSCALER_EVENT_REASONS
            )
        # Every pod of a gang gets the same event, so keep a few of the most recent.
        return sorted(selected, key=lambda event: event["last_timestamp"])[-MAX_AUTOSCALER_EVENTS:]

    def _sync(self, step: HelixJobStepWithContext) -> JobUpdate:
        """Sync job status from Kubernetes."""
        k8s_job: V1Job | None = self.get_job_by_name(name_for_step(step))

        if step.status == HelixJobStatus.ACTIVE:
            if k8s_job is not None and (
                result := self.enforce_sync_ttl(
                    step,
                    step_ttl_seconds_active(step, self._execution_profile_config.ttl_seconds_active),
                    k8s_job,
                    before_active=False,
                )
            ):
                return result
            if k8s_job is not None and not _step_workload_has_finished(k8s_job) and self.check_step_is_stale(step):
                update_all_tasks(self._nemo_client, self._core_v1, self.namespace, step)
                self.terminate_job(k8s_job)
                message = staleness_error_message(require_staleness_timeout_seconds(step))
                return JobUpdate(
                    status=HelixJobStatus.ERROR,
                    status_details={
                        "message": message,
                        "events": self.get_kube_job_events(k8s_job),
                    },
                    error_details={
                        "message": message,
                    },
                )
            return self.sync_active(step, k8s_job)
        elif step.status == HelixJobStatus.PENDING:
            if k8s_job is not None and (result := self.enforce_image_pull_ttl(step, k8s_job)):
                return result
            if k8s_job is not None:
                ttl_seconds, capacity_message = self._pending_ttl(step)
                if result := self.enforce_sync_ttl(
                    step,
                    ttl_seconds,
                    k8s_job,
                    before_active=True,
                    capacity_message=capacity_message,
                ):
                    return result
            return self.sync_pending(step, k8s_job)
        elif step.status == HelixJobStatus.CANCELLING:
            return self.sync_terminate_job(step, k8s_job)
        elif step.status == HelixJobStatus.PAUSING:
            return self.sync_pausing(step, k8s_job)
        else:
            raise ValueError(f"Unhandled job step status: {step.status}")

    def get_kube_job_events(self, job: V1Job) -> list[KubernetesEventDetails]:
        """Get events related to a Kubernetes Job."""
        job_name = job.metadata.name
        try:
            events_list = self._core_v1.list_namespaced_event(
                namespace=self.namespace,
                field_selector=build_event_field_selector(
                    kind="Job",
                    api_version="batch/v1",
                    name=job_name,
                ),
            )
            events = []
            for event in events_list.items:
                events.append(
                    {
                        "type": event.type,
                        "reason": event.reason,
                        "message": event.message,
                        "first_timestamp": str(event.first_timestamp),
                        "last_timestamp": str(event.last_timestamp),
                        "count": event.count,
                    }
                )
            logger.debug(
                "Got events for Kubernetes Job",
                extra={"job_name": job_name, "namespace": self.namespace, "events": events},
            )
            return events
        except ApiException:
            logger.exception(
                "Failed to get events for Kubernetes Job", extra={"job_name": job_name, "namespace": self.namespace}
            )
            return []

    def preemption_reason(self, step: HelixJobStepWithContext, job: V1Job) -> str | None:
        """Why the scheduler took an active step's pods away, or None (it records an ``Evict`` PodGroup event)."""
        if step.status not in (HelixJobStatus.PENDING, HelixJobStatus.ACTIVE):
            return None
        if not self._execution_profile_config.scheduler_name:
            return None
        if job.metadata is None or job.status is None:
            return None
        single_node_done = _job_num_nodes(job) <= 1 and _positive_count(job.status.succeeded)
        if job.status.completion_time is not None or single_node_done or _leader_completed(job):
            return None
        pods = list_pod_status(self._core_v1, job.metadata.namespace, common_labels_for_step(step))
        # Pods also stop when a rank crashes (the Job fails and its siblings are deleted), so only an Evict event
        # from the scheduler marks a preemption.
        if (
            any(pod.terminating for pod in pods)
            or _positive_count(job.status.failed)
            or _failed_condition(job.status) is not None
            or any(p.errors for p in pods)
        ):
            evictions = [event for event in self.get_kai_pod_group_events(job) if event.get("reason") == "Evict"]
            if evictions:
                return str(evictions[-1].get("message") or "evicted by the scheduler")
        return None

    def preempted_update(self, step: HelixJobStepWithContext, job: V1Job) -> JobUpdate | None:
        """Pause a preempted step so the reconciler resumes it, or fail it with a message naming the cause."""
        reason = self.preemption_reason(step, job)
        if reason is None:
            return None
        count = int((step.status_details or {}).get(PREEMPTION_COUNT) or 0) + 1
        limit = self._execution_profile_config.max_preemptions
        message = f"Job was preempted by the scheduler ({reason})"
        can_pause = configured_pause_deadline_seconds(step) > 0
        if can_pause and count <= limit:
            details = {"message": f"{message}; pausing to resume when capacity returns"}
            details.update({PAUSE_REASON: PAUSE_REASON_PREEMPTED, PREEMPTION_COUNT: count})
            return JobUpdate(status=HelixJobStatus.PAUSING, status_details=details)
        message += " and " + (f"max_preemptions ({limit}) is used up" if can_pause else "cannot be paused to resume")
        return JobUpdate(
            status=HelixJobStatus.ERROR,
            status_details={"message": message, PREEMPTION_COUNT: count, "events": self.get_kube_job_events(job)},
            error_details={"message": message},
        )

    def create_step_update(self, step: HelixJobStepWithContext, job: V1Job) -> JobUpdate:
        if (preempted := self.preempted_update(step, job)) is not None:
            return _with_ended_capacity_wait_cleared(step, preempted)
        status, status_details = map_kubernetes_job_status_to_step_status(job, self._core_v1, step)
        error_message: str | None = None
        if status == HelixJobStatus.ERROR:
            error_message = _status_details_message(status_details, "Job encountered an error")
        status_details["events"] = self.get_kube_job_events(job)
        if status == HelixJobStatus.PENDING and self._execution_profile_config.scheduler_name:
            status_details["events"].extend(self.get_kai_pod_group_events(job))
        if status == HelixJobStatus.PENDING and status_details.get("waiting_for_capacity"):
            status_details["events"].extend(self.get_autoscaler_pod_events(step, job))
        status_details = _clear_ended_capacity_wait(step, status_details)
        status_details.update(image_digest_updates(step.status_details, _task_image_id(self._core_v1, job, step)))
        task_has_error = update_all_tasks(self._nemo_client, self._core_v1, self.namespace, step)
        teardown_lifecycle_statuses = {
            HelixJobStatus.PAUSING,
            HelixJobStatus.PAUSED,
            HelixJobStatus.CANCELLING,
            HelixJobStatus.CANCELLED,
        }
        # Task-level errors can appear while Kubernetes is tearing down pods for
        # a requested pause or cancel. Preserve those user-requested lifecycle
        # states so the dispatcher can finish transitioning to PAUSED/CANCELLED.
        if task_has_error and status in teardown_lifecycle_statuses:
            logger.debug(
                "Task error observed during container teardown",
                extra={
                    "workspace": step.workspace,
                    "job": step.job,
                    "step": step.name,
                    "status": status,
                },
            )
        elif task_has_error:
            status = HelixJobStatus.ERROR
            task_error_message = "One or more tasks are in error state"
            if error_message is None:
                error_message = task_error_message
            else:
                error_message = f"{error_message}; {task_error_message}"
        if self._workload_delegations.should_manage_step(step):
            target = self._workload_delegation_target_for_job(job)
            if target is not None:
                if status in HelixJobStatus.terminals():
                    self._workload_delegations.revoke_for_target(target)
                else:
                    self._workload_delegations.ensure_for_target(step, target)
        error_details = {"message": error_message} if error_message is not None else {}
        if _kubernetes_job_workload_is_finished(job, status):
            self._delete_step_network_policy(job.metadata.name)
        return JobUpdate(status=status, status_details=status_details, error_details=error_details)

    def enforce_image_pull_ttl(self, step: HelixJobStepWithContext, k8s_job: V1Job) -> JobUpdate | None:
        """Fail a step whose image the kubelet has been retrying for too long.

        ``ImagePullBackOff`` is recoverable, so a single failed attempt must not
        fail the step -- a registry blip resolves on its own. A reference that
        can never resolve, though, backs off forever, and the only other
        backstop is ``ttl_seconds_before_active``: far longer, and its message
        reports a scheduling timeout that never mentions the image.

        The budget runs from the first failed pull, not from when the step went
        pending, so time the pod spent waiting to be scheduled does not eat into
        the grace a transient registry fault gets.
        """
        message = image_pull_backoff_failure(
            self._core_v1,
            self.namespace,
            step,
            self._execution_profile_config.ttl_seconds_image_pull,
        )
        if message is None:
            return None

        self.terminate_job(k8s_job)
        update_all_tasks(self._nemo_client, self._core_v1, self.namespace, step)
        return JobUpdate(
            status=HelixJobStatus.ERROR,
            status_details={"message": message, "events": self.get_kube_job_events(k8s_job)},
            error_details={"message": message},
        )

    def _pending_ttl(self, step: HelixJobStepWithContext) -> tuple[int, str | None]:
        """The time a pending step may take to start, and the scheduler's message when it waits for capacity.

        A step with pods may be waiting for a node autoscaler, or its pods may just have started and the step not
        yet be marked active. So once ``ttl_seconds_before_active`` is spent it gets
        ``ttl_seconds_waiting_for_capacity`` when that is longer. Image pulls that fail have their own budget
        (``ttl_seconds_image_pull``).
        """
        config = self._execution_profile_config
        base = config.ttl_seconds_before_active
        extended = config.ttl_seconds_waiting_for_capacity
        if extended is None or extended <= base or not self.check_step_ttl_before_active(step, base):
            return base, None
        pods = list_pod_status(self._core_v1, self.namespace, common_labels_for_step(step))
        if not pods:
            return base, None
        return extended, next((pod.unschedulable_message for pod in pods if pod.unschedulable_message), None)

    def enforce_sync_ttl(
        self,
        step: HelixJobStepWithContext,
        ttl_seconds: int,
        k8s_job: V1Job,
        *,
        before_active: bool = False,
        capacity_message: str | None = None,
    ) -> JobUpdate | None:
        ttl_exceeded = (
            self.check_step_ttl_before_active(step, ttl_seconds)
            if before_active
            else self.check_step_ttl(step, ttl_seconds)
        )
        if not ttl_exceeded:
            return None
        if _step_workload_has_finished(k8s_job):
            # The reconciler can reach a step long after Kubernetes finished its Job, or after the leader of a
            # multi-node Job succeeded. Timing it out now would delete the Job and replace its real outcome with
            # a false timeout, so let the normal sync record whether it completed or failed.
            logger.info(
                "Skipping TTL timeout for a Kubernetes Job that already finished",
                extra={
                    "job_name": _job_name(k8s_job),
                    "namespace": _job_namespace(k8s_job),
                    "ttl_seconds": ttl_seconds,
                },
            )
            return None
        if before_active and step_pods_have_started(self._core_v1, self.namespace, step, _job_num_nodes(k8s_job)):
            # The record can still say PENDING after every pod started because the reconciler lags; the normal
            # sync records ACTIVE instead.
            logger.info(
                "Skipping pre-active TTL timeout for a Kubernetes Job whose pods started",
                extra={"job_name": _job_name(k8s_job), "namespace": _job_namespace(k8s_job)},
            )
            return None
        self.terminate_job(k8s_job)
        status = HelixJobStatus.ERROR
        message = f"Job timed out after reaching max TTL of {ttl_seconds} seconds"
        if capacity_message:
            message = f"Job timed out after {ttl_seconds} seconds waiting for cluster capacity: {capacity_message}"
        status_details = {"message": message}
        error_details = {"message": message}
        status_details["events"] = self.get_kube_job_events(k8s_job)
        update_all_tasks(self._nemo_client, self._core_v1, self.namespace, step)
        return JobUpdate(status=status, status_details=status_details, error_details=error_details)

    def sync_active(self, step: HelixJobStepWithContext, job: V1Job | None) -> JobUpdate:
        job_name = name_for_step(step)
        if job is None:
            logger.error("Job not found: %s", job_name)
            self._workload_delegations.revoke_by_key(namespace=self.namespace, name=job_name)
            # Job was deleted
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                error_details={"message": "Job not found when checking for active status"},
            )
        else:
            return self.create_step_update(step, job)

    def sync_pending(self, step: HelixJobStepWithContext, job: V1Job | None) -> JobUpdate:
        if job is None:
            logger.error("Job not found: %s", name_for_step(step))
            # Job doesn't exist whien it should, so we consider it an error
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                error_details={"message": "Job not found when checking for pending status"},
            )
        else:
            return self.create_step_update(step, job)

    def sync_terminate_job(self, step: HelixJobStepWithContext, job: V1Job | None) -> JobUpdate:
        if job is None:
            self._workload_delegations.revoke_by_key(namespace=self.namespace, name=name_for_step(step))
            return JobUpdate(
                status=HelixJobStatus.CANCELLED,
                status_details={"message": "Job is cancelled"},
            )
        else:
            self.terminate_job(job)
            return self.create_step_update(step, job)

    def sync_pausing(self, step: HelixJobStepWithContext, job: V1Job | None) -> JobUpdate:
        return _with_ended_capacity_wait_cleared(step, self._sync_pausing(step, job))

    def _sync_pausing(self, step: HelixJobStepWithContext, job: V1Job | None) -> JobUpdate:
        """Leave a pausing workload running until it exits or the pause deadline passes.

        Exit 75 is a pause. Exit 0 means training finished. Any other exit is an error.
        An exit counts when the task exited before the deadline, even if it is seen
        later. When the exit time is unreadable, the deadline is checked against now.
        A missing Job has nothing left to stop, and a task that never started, for
        example in a pod that cannot be scheduled, has nothing to save, so either
        way the step is paused, whatever the deadline.
        """
        if job is None:
            return JobUpdate(status=HelixJobStatus.PAUSED, status_details={"message": "Job is paused"})

        pods = _pods_for_job(self._core_v1, job, step)
        digest_details = image_digest_updates(step.status_details, first_task_image_id(pods))
        running, exit_code = classify_task_containers(pods)
        if not running and exit_code is None:
            exit_code = _job_object_pause_exit_code(job)
        if (
            exit_code not in (None, 0, PAUSE_EXIT_CODE)
            and (step.status_details or {}).get(PAUSE_REASON) == PAUSE_REASON_PREEMPTED
        ):
            # Killed before it could write a pause checkpoint: resume continues from the last one.
            exit_code = PAUSE_EXIT_CODE
        live_pods = job.status is not None and _positive_count(job.status.active)
        if exit_code is None and task_never_started(pods, workload_has_live_pods=live_pods):
            update_tasks_with_pause_outcome(
                self._nemo_client, self._core_v1, self.namespace, step, pods, HelixJobStatus.PAUSED, {}
            )
            self.terminate_job(job)
            return JobUpdate(status=HelixJobStatus.PAUSED, status_details={"message": UNSTARTED_PAUSE_MESSAGE})
        if not running and exit_code is not None and not pause_deadline_exceeded(step, now=last_task_exit_time(pods)):
            return _pause_exit_update(self, step, job, pods, exit_code, digest_details)
        if pause_deadline_exceeded(step):
            message = "Pause deadline exceeded"
            update_tasks_with_pause_outcome(
                self._nemo_client, self._core_v1, self.namespace, step, pods, HelixJobStatus.ERROR, {"message": message}
            )
            self.terminate_job(job)
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": message},
                error_details={"message": message},
            )
        return JobUpdate(
            status=HelixJobStatus.PAUSING,
            status_details={"message": "Job is being paused", **digest_details},
        )

    def sync_suspend_job(self, step: HelixJobStepWithContext, job: V1Job | None) -> JobUpdate:
        if job is None:
            # Job not found
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                error_details={"message": "Job not found while suspending"},
            )

        if not self.is_suspended(job):
            self.suspend_job(job)
            # After suspending, get the updated job to pass for status updates
            job = self.get_job_by_name(name_for_step(step))
            if job is None:
                return JobUpdate(
                    status=HelixJobStatus.ERROR,
                    error_details={"message": "Job not found after suspending"},
                )
        return self.create_step_update(step, job)

    def is_suspended(self, job: V1Job) -> bool:
        if job.spec and job.spec.suspend is not None:
            if job.spec.suspend:
                return True
        return False

    def suspend_job(self, job: V1Job):
        job_name = job.metadata.name
        logger.info("Suspending Kubernetes Job", extra={"job_name": job_name, "namespace": self.namespace})
        self._batch_v1.patch_namespaced_job(name=job_name, namespace=self.namespace, body={"spec": {"suspend": True}})

    def resume_job(self, job: V1Job):
        job_name = job.metadata.name
        logger.info("Resuming Kubernetes Job", extra={"job_name": job_name, "namespace": self.namespace})
        self._batch_v1.patch_namespaced_job(name=job_name, namespace=self.namespace, body={"spec": {"suspend": False}})

    def _ranks_released(self, job: V1Job) -> bool:
        """Whether every pod of a multi-node Job whose leader finished has stopped, so its volume is free.

        Suspending the Job makes Kubernetes stop the remaining ranks but keeps the Job, so the caller can clean up
        persistent storage after they are gone and delete the Job last.
        """
        pods = list_pod_status(self._core_v1, self.namespace, {JOB_NAME_LABEL: job.metadata.name})
        if all(pod.phase in ("Succeeded", "Failed") for pod in pods):
            return True
        if not self.is_suspended(job):
            self.suspend_job(job)
        return False

    def terminate_job(self, job: V1Job):
        job_name = job.metadata.name
        if job.metadata.labels.get(JOB_MANAGED_BY_LABEL) != JOB_MANAGED_BY_JOBS_CONTROLLER:  # type: ignore[union-attr]
            logger.warning(
                "Skipping delete of Kubernetes job (not managed by jobs-controller)",
                extra=dict(job_name=job_name, namespace=self.namespace),
            )
            return
        logger.info("Deleting Kubernetes Job", extra={"job_name": job_name, "namespace": self.namespace})
        target = self._workload_delegation_target_for_job(job)
        if target is not None:
            self._workload_delegations.revoke_for_target(target)
        try:
            self._batch_v1.delete_namespaced_job(
                name=job_name,
                namespace=self.namespace,
                body=client.V1DeleteOptions(
                    propagation_policy="Foreground",
                ),
            )
        except ApiException as e:
            if e.status == 404:
                logger.warning(
                    "Kubernetes job not found during termination (already deleted or not managed by jobs-controller)",
                    extra=dict(job_name=job_name, namespace=self.namespace),
                )
            else:
                raise
        delete_configmap(
            core_v1=self._core_v1,
            namespace=self.namespace,
            name=job_name,
        )
        self._delete_step_network_policy(job_name)

    def _delete_step_network_policy(self, name: str | None) -> None:
        if not name or not self._execution_profile_config.step_network_policies_enabled:
            return
        delete_step_network_policy(self._networking_v1, self.namespace, name)

    def reclaim_persistent_storage(self, workspace: str, job: str, *, job_id: str) -> bool:
        storage = self._execution_profile_config.storage
        if storage is None:
            return True
        return reclaim_job_persistent_storage(
            namespace=self.namespace,
            batch_v1=self._batch_v1,
            pvc_name=storage.pvc_name,
            workspace=workspace,
            storage_key=job,
            job_id=job_id,
            permissions_image=storage.volume_permissions_image,
            execution_backend=self.BACKEND_NAME,
            execution_profile=self._profile_name,
            job_metadata=self._execution_profile_config.job_metadata,
            pod_metadata=self._execution_profile_config.pod_metadata,
            pod_security_context=self._execution_profile_config.pod_security_context,
        )

    def cleanup_steps(self, on_progress: Callable[[], None] | None = None):
        self._configmap_sweeper.sweep(on_progress)
        jobs = self.get_kubernetes_job_list_by_labels(labels=KUBE_JOB_SELECTOR_LABELS)
        jobs_by_name = {job.metadata.name: job for job in jobs}
        labels_by_name = {name: job.metadata.labels or {} for name, job in jobs_by_name.items()}
        for name in self.cancelled_step_workloads(labels_by_name, on_progress):
            self.terminate_job(jobs_by_name.pop(name))
            if on_progress is not None:
                on_progress()
        cleanup_immediately = self._execution_profile_config.cleanup_completed_jobs_immediately
        for job in jobs_by_name.values():
            # Workers wait on the leader, so when it finishes they keep the Job open. Treat that Job as completed:
            # it is deleted only once the step is stored as terminal, so a failed status write is retried while the
            # Job is still there. Only the profile that created the Job may do this: its PVC is the one to clean.
            leader_done = (
                _leader_completed(job)
                and not _kubernetes_job_has_finished(job)
                and job.metadata.labels.get(JOB_EXECUTION_PROFILE_LABEL) == self._profile_name
            )
            # Cleanup completed jobs immediately if the config says to. Otherwise rely on k8s job TTL.
            if leader_done or (cleanup_immediately and job.status.completion_time is not None):
                # Extract job_id and step_name from labels
                job_id = job.metadata.labels.get(JOB_ID_LABEL)
                attempt_id = job.metadata.labels.get(JOB_ATTEMPT_ID_LABEL)
                step_name = job.metadata.labels.get(JOB_STEP_NAME_LABEL)
                workspace_id = job.metadata.labels.get(JOB_WORKSPACE_ID_LABEL)
                job_type = job.metadata.labels.get(JOB_TYPE_LABEL)

                # Cleanup jobs have similar labels but are of a different type, and cleanup on their own.
                if job_type is not None and job_type != JOB_TYPE_JOB:
                    continue

                # Skip jobs missing required labels (e.g. old or manually created); avoid calling the Jobs API with None.
                if not job_id or not step_name or not workspace_id:
                    logger.warning(
                        "Skipping cleanup for Kubernetes job with missing labels (job_id, step_name, or workspace_id)",
                        extra={
                            "job_name": job.metadata.name,
                            "job_id": job_id,
                            "step_name": step_name,
                            "workspace_id": workspace_id,
                        },
                    )
                    continue

                # Only delete once this platform stores the step as terminal. A step it does not know may belong
                # to another platform sharing the namespace; the Job's TTL collects it.
                try:
                    is_terminal = self.check_step_is_terminal(
                        job=job_id,
                        step_name=step_name,
                        workspace=workspace_id,
                        attempt_id=attempt_id,
                        step_id=job.metadata.labels.get(JOB_STEP_ID_LABEL),
                    )
                except Exception:
                    # One failed lookup must not stop the cleanup of the other jobs. The next pass retries it.
                    logger.exception("Could not check whether the step is terminal", extra={"job_id": job_id})
                    continue
                if not is_terminal:
                    logger.debug(
                        "Skipping cleanup for kubernetes job as step is not in terminal state",
                        extra={
                            "job_id": job_id,
                            "step_name": step_name,
                            "workspace_id": workspace_id,
                        },
                    )
                    continue

                uses_persistent_storage = job.metadata.labels.get(JOB_USES_PERSISTENT_STORAGE_LABEL) == "true"
                if cleanup_immediately and uses_persistent_storage and self._execution_profile_config.storage:
                    if self.check_job_persistent_storage_cleanup_allowed(
                        job=job_id,
                        step_name=step_name,
                        workspace=workspace_id,
                        attempt_id=attempt_id,
                    ):
                        if leader_done and not self._ranks_released(job):
                            # Files may still be open in a rank. Retry on the next pass, once they have stopped.
                            continue
                        logger.info(
                            "Cleaning up persistent storage for successful job",
                            extra={
                                "workspace_id": workspace_id,
                                "job_id": job_id,
                            },
                        )
                        cleanup_workload_persistent_storage(
                            namespace=self.namespace,
                            batch_v1=self._batch_v1,
                            pvc_name=self._execution_profile_config.storage.pvc_name,
                            workspace=workspace_id,
                            storage_key=job_id,
                            workload_labels=job.metadata.labels,
                            step_name=step_name,
                            permissions_image=self._execution_profile_config.storage.volume_permissions_image,
                            execution_backend=self.BACKEND_NAME,
                            execution_profile=self._profile_name,
                            job_metadata=self._execution_profile_config.job_metadata,
                            pod_metadata=self._execution_profile_config.pod_metadata,
                            pod_security_context=self._execution_profile_config.pod_security_context,
                        )
                    else:
                        logger.debug(
                            "Skipping persistent storage cleanup for job",
                            extra={
                                "workspace_id": workspace_id,
                                "job_id": job_id,
                                "step_name": step_name,
                            },
                        )

                logger.debug(
                    "Garbage collecting kubernetes job",
                    extra={
                        "kubernetes_job_name": job.metadata.name,
                        "namespace": self.namespace,
                        "job_id": job_id,
                        "step_name": step_name,
                        "workspace_id": workspace_id,
                    },
                )
                self.terminate_job(job)


class CPUKubernetesJobBackend(KubernetesJobBackend[CPUExecutionProvider]):
    """Kubernetes job backend for CPU execution."""

    def schedule(
        self,
        executor_config: CPUExecutionProvider,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        return self.schedule_job(executor_config.container, step)

    def sync(
        self,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        return self._sync(step)


class GPUKubernetesJobBackend(KubernetesJobBackend[GPUExecutionProvider]):
    """Kubernetes job backend for GPU execution."""

    def schedule(
        self,
        executor_config: GPUExecutionProvider,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        if executor_config.resources is not None and executor_config.resources.num_gpus is not None:
            num_gpus = executor_config.resources.num_gpus
        elif self._execution_profile_config.num_gpus is not None:
            num_gpus = self._execution_profile_config.num_gpus
        else:
            num_gpus = 1

        return self.schedule_job(
            container=executor_config.container,
            step=step,
            num_gpus=num_gpus,
            executor_resources=executor_config.resources,
        )

    def sync(
        self,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        return self._sync(step)


class DistributedGPUKubernetesJobBackend(KubernetesJobBackend[DistributedGPUExecutionProvider]):
    """Kubernetes job backend for multi-node GPU execution.

    A multi-node step runs as an indexed Job with one pod per node. The scheduler named in the profile
    (for example KAI Scheduler) gangs the pods.
    """

    def schedule(
        self,
        executor_config: DistributedGPUExecutionProvider,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        resources = executor_config.resources
        if resources is not None and resources.num_gpus is not None:
            num_gpus = resources.num_gpus
        elif self._execution_profile_config.num_gpus is not None:
            num_gpus = self._execution_profile_config.num_gpus
        else:
            num_gpus = 1
        return self.schedule_job(
            container=executor_config.container,
            step=step,
            num_gpus=num_gpus,
            executor_resources=resources,
            num_nodes=(resources and resources.num_nodes) or 1,
        )

    def sync(
        self,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        return self._sync(step)


def _job_num_nodes(job: V1Job) -> int:
    """Number of pods of an indexed multi-node Job; 1 for any other Job."""
    spec = job.spec
    return spec.completions if spec and spec.completion_mode == "Indexed" else 1


def _leader_completed(job: V1Job) -> bool:
    """Whether the leader (index 0) of an indexed multi-node Job has succeeded.

    Workers wait on the leader, so the Job itself stays open until they are stopped. Only index 0 counts: a
    successful worker does not end the step. Kubernetes records finished indexes as ranges, like ``0,2-3``.
    """
    status = job.status
    if _job_num_nodes(job) <= 1 or status is None or not status.completed_indexes:
        return False
    for part in status.completed_indexes.split(","):
        first, _, last = part.strip().partition("-")
        if first.isdigit() and int(first) <= 0 <= int(last or first):
            return True
    return False


def _step_workload_has_finished(job: V1Job) -> bool:
    """Whether the step's outcome is already decided: the Job finished, or a multi-node leader succeeded.

    The TTL and staleness timeouts must skip such a workload, or they would replace the real outcome with an error.
    """
    return _kubernetes_job_has_finished(job) or _leader_completed(job)


def _status_details_message(status_details: KubernetesStatusDetails, default: str) -> str:
    message = status_details.get("message")
    if isinstance(message, str):
        return message
    return default


def _job_name(job: V1Job) -> str | None:
    metadata = job.metadata
    if metadata is None:
        return None
    return metadata.name


def _job_namespace(job: V1Job) -> str | None:
    metadata = job.metadata
    if metadata is None:
        return None
    return metadata.namespace


def _failed_condition(job_status: V1JobStatus) -> V1JobCondition | None:
    """The Job's Failed=True condition, which Kubernetes sets once the Job has stopped for good."""
    for condition in job_status.conditions or []:
        if condition.type == "Failed" and condition.status == "True":
            return condition
    return None


def _final_status_from_job_status(job_status: V1JobStatus) -> tuple[HelixJobStatus, KubernetesStatusDetails] | None:
    """The COMPLETED or ERROR result the Job's own status decides, or None when the pods decide it.

    A Failed=True condition is terminal whatever the failed-pod count, because Kubernetes also sets it for
    reasons such as DeadlineExceeded. A counted failure without that condition is also ERROR: Helix Jobs
    run one pod with backoff_limit=0, so the pod has already failed and Kubernetes is only catching up.
    """
    if job_status.completion_time is not None:
        return HelixJobStatus.COMPLETED, {"message": f"Job has completed successfully at {job_status.completion_time}"}

    failed_condition = _failed_condition(job_status)
    if failed_condition is not None:
        return HelixJobStatus.ERROR, {"message": f"Job failed: {failed_condition.message}"}

    if job_status.failed and job_status.conditions is not None:
        cond_summary = [
            {"type": condition.type, "status": condition.status, "message": condition.message}
            for condition in job_status.conditions
        ]
        return HelixJobStatus.ERROR, {
            "message": f"Job reports {job_status.failed} failure(s) but no Failed condition is True yet",
            "kubernetes_conditions": cond_summary,
        }
    return None


def _kubernetes_job_has_finished(job: V1Job) -> bool:
    """Whether map_kubernetes_job_status_to_step_status reports this Job as COMPLETED or ERROR from its status alone.

    A finished Job skips the TTL and staleness timeouts, so this must not be broader than the mapper:
    a Job called finished here that the mapper still sees as running would never be ended.
    """
    return job.status is not None and _final_status_from_job_status(job.status) is not None


def _kubernetes_job_workload_is_finished(job: V1Job, status: HelixJobStatus) -> bool:
    """Whether Kubernetes has stopped this Job, so its NetworkPolicy can be removed.

    The platform status can be ERROR while pods are still running. The policy stays until the
    Job has completed, Kubernetes has recorded a Failed condition, or cancellation has drained
    every pod.
    """
    job_status = job.status
    if job_status is not None and job_status.completion_time is not None:
        return True
    if status == HelixJobStatus.CANCELLED:
        return True
    return job_status is not None and _failed_condition(job_status) is not None


def map_kubernetes_job_status_to_step_status(
    job: V1Job, core_v1: client.CoreV1Api, step: HelixJobStepWithContext
) -> tuple[HelixJobStatus, KubernetesStatusDetails]:
    status: V1JobStatus = job.status

    is_cancelling = step.status == HelixJobStatus.CANCELLING

    if status is None:
        raise ValueError("Kubernetes Job status is None")

    final_status = _final_status_from_job_status(status)
    if final_status is not None:
        return final_status
    if status.failed:
        raise ValueError("Kubernetes Job has failed but no conditions are available to determine failure reason")

    pods = list_pod_status(core_v1, job.metadata.namespace, common_labels_for_step(step))
    errored_pods = [pod for pod in pods if pod.errors]
    running_pods = [pod for pod in pods if pod.phase == "Running"]
    pending_pods = [pod for pod in pods if pod.phase == "Pending"]

    # Check suspended/cancelling state BEFORE errored pods. When K8s suspends or
    # cancels a Job it sends SIGTERM to running pods, which causes them to appear
    # as "errored" (non-zero exit code). These terminated pods are expected — they
    # must not cause the reconciler to report ERROR.
    is_suspended = job.spec and job.spec.suspend is not None and job.spec.suspend
    is_active = len(running_pods) > 0
    if is_cancelling:
        if is_active:
            return HelixJobStatus.CANCELLING, {"message": "Job is being cancelled"}
        else:
            return HelixJobStatus.CANCELLED, {"message": "Job is cancelled"}
    if is_suspended:
        if is_active:
            return HelixJobStatus.PAUSING, {"message": "Job is being paused"}
        else:
            return HelixJobStatus.PAUSED, {"message": "Job is paused"}

    if errored_pods:
        return HelixJobStatus.ERROR, {"message": "Job has errored pods, check tasks for error details"}

    if (num_nodes := _job_num_nodes(job)) > 1:
        if _leader_completed(job) or any(pod.index == 0 and pod.phase == "Succeeded" for pod in pods):
            # Workers that wait on the leader would keep the Job open, so the step completes now.
            return HelixJobStatus.COMPLETED, {"message": "Leader pod completed; stopping the remaining pods"}
        started = sum(pod.phase in ("Running", "Succeeded") for pod in pods)
        if is_active and started < num_nodes:
            # Active only once every node runs (or has finished); the rest are still starting.
            return HelixJobStatus.PENDING, _pending_details(
                f"Job is pending with {started}/{num_nodes} pods running", pods
            )

    if is_active:
        return HelixJobStatus.ACTIVE, {"message": f"Job is active with {len(running_pods)}/{len(pods)} running pods"}
    # In some cases after resuming from suspension, the job status may not reflect active pods immediately.
    # Check for pods owned by the job and if there are any active pods, consider the job active.
    # If the pods are pending, the job is  pending.
    # If there are no pods yet, the job is pending.
    if pending_pods:
        return HelixJobStatus.PENDING, _pending_details(
            f"Job is pending with {len(pending_pods)}/{len(pods)} pending pods", pods
        )

    if not pods:
        logger.warning(
            "No pods yet for Job step; treating as pending",
            extra={
                "job_name": _job_name(job),
                "namespace": _job_namespace(job),
                "step_id": step.id,
            },
        )
        return HelixJobStatus.PENDING, {"message": "Waiting for pods to be created for this job"}

    mapped_status, details = aggregate_pod_statuses_for_job_step(pods)
    if mapped_status == HelixJobStatus.PENDING:
        logger.warning(
            "Job step status inferred as pending from pod states without Running/Pending phases",
            extra={
                "job_name": _job_name(job),
                "namespace": _job_namespace(job),
                "step_id": step.id,
                "job_status_summary": {
                    "active": status.active,
                    "succeeded": status.succeeded,
                    "failed": status.failed,
                },
                "pod_phases": [p.phase for p in pods],
            },
        )
    elif mapped_status == HelixJobStatus.COMPLETED:
        logger.info(
            "Job pods report success before batch Job completion_time was set",
            extra={
                "job_name": _job_name(job),
                "namespace": _job_namespace(job),
                "step_id": step.id,
            },
        )
    return mapped_status, details


# Events a node autoscaler records on a pod it was asked to make room for.
AUTOSCALER_EVENT_REASONS = frozenset({"TriggeredScaleUp", "FailedScaleUp", "NotTriggerScaleUp"})
MAX_AUTOSCALER_EVENTS = 5


def _clear_ended_capacity_wait(step: HelixJobStepWithContext, status_details: dict) -> dict:
    """Status details merge into the stored ones, so a wait for capacity that ended has to be cleared explicitly.

    A step that was waiting (``waiting_for_capacity`` stored as true) and whose new report does not say so any more
    stops waiting, whatever status it moves to: running, completed, paused.
    """
    if (step.status_details or {}).get("waiting_for_capacity") and "waiting_for_capacity" not in status_details:
        return {**status_details, "waiting_for_capacity": False, "scheduling_message": None}
    return status_details


def _with_ended_capacity_wait_cleared(step: HelixJobStepWithContext, update: JobUpdate) -> JobUpdate:
    details = _clear_ended_capacity_wait(step, update.status_details or {})
    return update if details == (update.status_details or {}) else update.model_copy(update={"status_details": details})


def _pending_details(message: str, pods: list[PodStatus]) -> KubernetesStatusDetails:
    """Status details for a pending step; a gang that does not fit is marked Unschedulable, which a node autoscaler acts on."""
    details: KubernetesStatusDetails = {"message": message}
    if unschedulable := next((pod.unschedulable_message for pod in pods if pod.unschedulable_message), None):
        details["waiting_for_capacity"] = True
        details["scheduling_message"] = unschedulable
    return details


def _pods_for_job(core_v1: client.CoreV1Api, job: V1Job, step: HelixJobStepWithContext) -> list:
    namespace = job.metadata.namespace if job.metadata is not None else None
    if namespace is None:
        return []
    return list_pods_by_labels(core_v1, namespace, common_labels_for_step(step))


def _task_image_id(core_v1: client.CoreV1Api, job: V1Job, step: HelixJobStepWithContext) -> str | None:
    return first_task_image_id(_pods_for_job(core_v1, job, step))


def _positive_count(value: object) -> bool:
    return isinstance(value, int) and value > 0


def _job_object_pause_exit_code(job: V1Job) -> int | None:
    """Fall back to the Job object when no task container exit code is readable."""
    status: V1JobStatus | None = job.status
    if status is None:
        return None
    if status.completion_time is not None or _positive_count(status.succeeded):
        return 0
    if _positive_count(status.failed):
        return 1
    return None


def _pause_exit_update(
    backend: KubernetesJobBackend,
    step: HelixJobStepWithContext,
    job: V1Job,
    pods: list,
    exit_code: int,
    digest_details: dict,
) -> JobUpdate:
    status, message, error_details = describe_paused_exit(exit_code)
    update_tasks_with_pause_outcome(
        backend._nemo_client, backend._core_v1, backend.namespace, step, pods, status, error_details
    )
    if status == HelixJobStatus.PAUSED:
        backend.terminate_job(job)
    return JobUpdate(
        status=status,
        status_details={"message": message, **digest_details},
        error_details=error_details or None,
    )
