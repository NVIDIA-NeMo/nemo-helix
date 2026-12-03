# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import logging
from collections.abc import Callable
from typing import Any, Literal

from kubernetes import client
from kubernetes.client import BatchV1Api, CoreV1Api, CustomObjectsApi
from kubernetes.client.rest import ApiException
from nemo_helix_plugin.jobs.constants import PAUSE_EXIT_CODE
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext
from nhx.common.auth import get_workload_delegation_audience
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.app.constants import (
    JOB_ATTEMPT_ID_LABEL,
    JOB_EXECUTION_BACKEND_LABEL,
    JOB_EXECUTION_PROFILE_LABEL,
    JOB_ID_LABEL,
    JOB_MANAGED_BY_JOBS_CONTROLLER,
    JOB_MANAGED_BY_LABEL,
    JOB_MULTINODE_NETWORKING_ANNOTATION,
    JOB_NUM_NODES_ANNOTATION,
    JOB_STEP_NAME_LABEL,
    JOB_TYPE_JOB,
    JOB_TYPE_LABEL,
    JOB_UID_LABEL,
    JOB_USES_PERSISTENT_STORAGE_LABEL,
    JOB_WORKSPACE_ID_LABEL,
    KUBE_JOB_SELECTOR_LABELS,
)
from nhx.core.jobs.app.lifecycle import (
    configured_pause_deadline_seconds,
    describe_paused_exit,
    image_digest_updates,
    pause_deadline_exceeded,
)
from nhx.core.jobs.app.providers import DistributedGPUExecutionProvider
from nhx.core.jobs.app.schemas import BaseExecutionProfile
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
    BaseKubernetesExecutionProfileConfig,
    adopt_step_network_policy,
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
    list_pods_by_labels,
    load_kubernetes_config,
    name_for_step,
    reclaim_job_persistent_storage,
    task_never_started,
    update_all_tasks,
    update_tasks_with_pause_outcome,
)
from nhx.core.jobs.controllers.backends.kubernetes.configmaps import StepConfigMapSweeper, adopt_step_configmap
from nhx.core.jobs.controllers.backends.kubernetes.workload_delegations import (
    KubernetesPodBoundWorkloadDelegationManager,
    KubernetesPodBoundWorkloadDelegationTarget,
)
from nhx.core.jobs.controllers.backends.workload_tokens import create_authenticated_workload_delegation_store
from pydantic import Field

logger = logging.getLogger(__name__)

# Phases after which Volcano has stopped the Job, so a TTL timeout would only replace its real outcome.
VOLCANO_FINISHED_PHASES = ("Completed", "Failed", "Terminated")


class VolcanoJobExecutionProfileConfig(BaseKubernetesExecutionProfileConfig):
    """Configuration for Volcano Job Execution Profile"""

    queue: str = Field(
        default="default",
        description="The Volcano queue to submit the job to.",
    )
    scheduler_name: str = Field(
        default="volcano",
        description="The scheduler name to use for the Volcano job.",
    )

    max_retry: int = Field(default=0, description="maxRetry indicates the maximum number of retries allowed by the job")

    plugins: dict[str, Any] = Field(
        default_factory=dict,
        description="plugins indicates the plugins used by Volcano when the job is scheduled. We always add the pytorch plugin if more than one node.",
    )

    enable_multi_node_networking: bool = Field(
        default=True,
        description="Enable multi-node networking injection. Sets annotations to trigger Kyverno policy mutations.",
    )


class VolcanoJobExecutionProfile(BaseExecutionProfile):
    """Volcano Job Execution Profile"""

    backend: Literal["volcano_job"] = "volcano_job"
    config: VolcanoJobExecutionProfileConfig = Field(
        description="Additional configuration for the kubernetes executor",
    )

    @property
    def supports_persistent_storage(self) -> bool:
        """Indicates if the execution profile supports persistent storage."""
        return self.config.storage is not None and self.config.storage.pvc_name is not None


class VolcanoJobBackend(
    JobBackend[DistributedGPUExecutionProvider, VolcanoJobExecutionProfileConfig],
):
    BACKEND_NAME: str = "volcano_job"

    def init(self):
        load_kubernetes_config()
        self._core_v1 = CoreV1Api()
        self._custom_v1 = CustomObjectsApi()
        self._batch_v1 = BatchV1Api()
        self._networking_v1 = client.NetworkingV1Api()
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
        self._core_v1.api_client.close()
        self._custom_v1.api_client.close()
        self._networking_v1.api_client.close()
        return

    def _workload_delegation_target_for_volcano_job(
        self, job: dict
    ) -> KubernetesPodBoundWorkloadDelegationTarget | None:
        metadata = job.get("metadata", {}) or {}
        job_name = metadata.get("name")
        if not isinstance(job_name, str) or not job_name:
            logger.warning("Skipping Volcano workload delegation reconciliation for job with missing name")
            return None

        service_account_name = self._execution_profile_config.service_account_name
        for task in job.get("spec", {}).get("tasks", []) or []:
            task_spec = task.get("template", {}).get("spec", {}) or {}
            task_service_account_name = task_spec.get("serviceAccountName") or task_spec.get("service_account_name")
            if isinstance(task_service_account_name, str) and task_service_account_name:
                service_account_name = task_service_account_name
                break

        return KubernetesPodBoundWorkloadDelegationTarget(
            namespace=metadata.get("namespace") or self.namespace,
            name=job_name,
            labels=metadata.get("labels", {}) or {},
            service_account_name=service_account_name,
        )

    def get_volcano_job_by_labels(self, labels: dict[str, str]) -> dict | None:
        jobs = self.get_volcano_job_list_by_labels(labels)
        if len(jobs) > 0:
            return jobs[0]
        return None

    def get_volcano_job_by_name(self, name: str) -> dict | None:
        """Return the Volcano job, or ``None`` only when Kubernetes reports it does not exist.

        Other lookup errors are raised: callers act on a missing job, for example by
        marking a pausing step paused, so an unknown state must not look like one.
        """
        try:
            return self._custom_v1.get_namespaced_custom_object(
                group="batch.volcano.sh",
                version="v1alpha1",
                namespace=self.namespace,
                plural="jobs",
                name=name,
            )
        except ApiException as e:
            if e.status == 404:
                return None
            logger.warning("Error API fetching Volcano job by name: %s", e.reason)
            raise
        except Exception:
            logger.exception("Unexpected error fetching Volcano job by name")
            raise

    def get_volcano_job_list_by_labels(self, labels: dict[str, str]) -> list[dict]:
        label_selector = ",".join([f"{k}={v}" for k, v in labels.items()])
        try:
            job_list = self._custom_v1.list_namespaced_custom_object(
                group="batch.volcano.sh",
                version="v1alpha1",
                namespace=self.namespace,
                plural="jobs",
                label_selector=label_selector,
            )
            if "items" in job_list and len(job_list["items"]) > 0:
                return job_list["items"]
        except ApiException as e:
            # 404 means the Volcano CRD (batch.volcano.sh/v1alpha1) is not installed.
            # This is distinct from "no matching jobs" which returns 200 with empty items.
            if e.status == 404:
                logger.debug("Volcano CRD not found (batch.volcano.sh/v1alpha1) - Volcano may not be installed")
            else:
                logger.warning("Error API fetching Volcano jobs: %s", e.reason)
        except Exception:
            logger.exception("Unexpected error fetching Volcano jobs")
        return []

    def schedule(
        self,
        executor_config: DistributedGPUExecutionProvider,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        """
        Schedule a Volcano Job using the Volcano Job CRD.
        """
        job_name = name_for_step(step)
        if step.status == HelixJobStatus.RESUMING:
            try:
                existing_job = self.get_volcano_job_by_name(job_name)
            except Exception as exc:
                raise SchedulingDeferred(f"Could not check for the previous Volcano job '{job_name}'") from exc
            if existing_job is not None:
                # The paused job is deleted with foreground propagation, so it can still exist. The
                # new job has the same name, so creating it before the old one is gone fails with
                # 409. Delete it and retry on a later tick.
                if not (existing_job.get("metadata") or {}).get("deletionTimestamp"):
                    logger.info(
                        "Removing previous Volcano job before scheduling the step again",
                        extra={"job_name": job_name, "namespace": self.namespace},
                    )
                    self.terminate_job(existing_job)
                raise SchedulingDeferred(f"Waiting for the previous Volcano job '{job_name}' to be deleted")

        # Basic labels for tracking
        common_labels = common_labels_for_step(step)
        common_labels[JOB_EXECUTION_BACKEND_LABEL] = self.BACKEND_NAME
        common_labels[JOB_EXECUTION_PROFILE_LABEL] = self._profile_name
        # Peers are admitted by this, not the job name (see build_step_network_policy).
        if step.job_id:
            common_labels[JOB_UID_LABEL] = step.job_id

        if executor_config.resources is not None and executor_config.resources.num_gpus is not None:
            num_gpus = executor_config.resources.num_gpus
        elif self._execution_profile_config.num_gpus is not None:
            num_gpus = self._execution_profile_config.num_gpus
        else:
            num_gpus = 1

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

        pod_template = create_pod_template_spec(
            step,
            self.namespace,
            executor_config.container,
            common_labels,
            self.get_secrets_environment_variable_for_injection(step),
            configmap_name,
            self._execution_profile_config,
            self._core_v1,
            num_gpus=num_gpus,
            executor_resources=executor_config.resources,
        )

        job_metadata = build_metadata(
            labels=common_labels,
            metadata=self._execution_profile_config.job_metadata,
        )
        job_metadata.name = job_name
        job_metadata.labels.pop(OWNER_ID_LABEL, None)
        if step.job_id is not None:
            job_metadata.labels[OWNER_ID_LABEL] = step.job_id

        # Volcano job policies. Unless the profile sets max_retry, a failed or deleted pod ends the
        # job, as a Kubernetes Job with no retries does: TerminateJob stops the other pods and keeps
        # the failed one. Volcano reads a maxRetry of 0 as unset and would restart the job three
        # times, training on after the step is marked error and writing checkpoints into the
        # storage a rerun resumes from.
        if self._execution_profile_config.max_retry:
            job_policies = [{"event": "PodFailed", "action": "RestartJob"}]
        else:
            job_policies = [
                {"event": "PodFailed", "action": "TerminateJob"},
                {"event": "PodEvicted", "action": "TerminateJob"},
            ]
        leader_policies = [
            {
                "event": "TaskCompleted",
                "action": "CompleteJob",
            }
        ]
        worker_policies: list[dict[str, Any]] = []
        if configured_pause_deadline_seconds(step) > 0:
            # A pod that exits 75 has written its pause checkpoint. Without this rule, the
            # PodFailed policy above stops the pods still saving. Task rules are checked before
            # job rules, and ResumeJob does nothing to a running job, so the other pods keep
            # running until they exit too. The job then ends Failed with every pod kept,
            # and sync_pausing reads the exit codes.
            #
            # Volcano reads a failed pod's exit code from its first container status, and
            # the kubelet sorts those by container name. A classic sidecar named before the
            # task container (istio-proxy, for example) hides the 75, so this rule cannot
            # match and the job is terminated. sync_pausing does not rely on this rule: it deletes
            # the job as soon as every task container has exited, which usually happens before
            # such a sidecar exits. Native sidecars are init containers and are not affected.
            pause_policy = {"exitCode": PAUSE_EXIT_CODE, "action": "ResumeJob"}
            leader_policies.append(pause_policy)
            worker_policies.append(pause_policy)

        # Volcano Job spec
        if executor_config.resources is not None and executor_config.resources.num_nodes is not None:
            num_nodes = executor_config.resources.num_nodes
        else:
            num_nodes = 1

        # Add multi-node networking annotations if enabled and multi-node
        if self._execution_profile_config.enable_multi_node_networking and num_nodes > 1:
            # Create a copy of annotations to avoid mutating the shared metadata object
            if pod_template.metadata.annotations is None:
                pod_template.metadata.annotations = {}
            else:
                pod_template.metadata.annotations = dict(pod_template.metadata.annotations)

            pod_template.metadata.annotations[JOB_MULTINODE_NETWORKING_ANNOTATION] = "true"
            pod_template.metadata.annotations[JOB_NUM_NODES_ANNOTATION] = str(num_nodes)

        if num_nodes <= 1:
            # (single task, minimal)
            tasks = [
                {
                    "name": "worker",
                    "replicas": 1,
                    "policies": leader_policies,
                    "template": to_full_dict(pod_template),
                }
            ]
        else:
            leader_task = {
                "name": "leader",
                "replicas": 1,
                "policies": leader_policies,
                "template": to_full_dict(pod_template),
            }
            worker_task: dict[str, Any] = {
                "name": "worker",
                "replicas": num_nodes - 1,
                "template": to_full_dict(pod_template),
            }
            if worker_policies:
                worker_task["policies"] = worker_policies
            tasks = [leader_task, worker_task]

        volcano_job_spec: dict[str, Any] = {
            "minAvailable": num_nodes,
            "queue": self._execution_profile_config.queue,
            "schedulerName": self._execution_profile_config.scheduler_name,
            "policies": job_policies,
            "tasks": tasks,
        }
        volcano_job: dict[str, Any] = {
            "apiVersion": "batch.volcano.sh/v1alpha1",
            "kind": "Job",
            "metadata": job_metadata.to_dict(),
            "spec": volcano_job_spec,
        }

        plugins = dict(self._execution_profile_config.plugins)
        # We always want the pytorch plugin in more than one node.
        if num_nodes > 1 and "pytorch" not in plugins:
            plugins["pytorch"] = ["--master=leader", "--worker=worker", "--port=23456"]
        if plugins:
            volcano_job_spec["plugins"] = plugins

        if self._execution_profile_config.max_retry is not None:
            volcano_job_spec["maxRetry"] = self._execution_profile_config.max_retry

        try:
            created = self._custom_v1.create_namespaced_custom_object(
                group="batch.volcano.sh",
                version="v1alpha1",
                namespace=self.namespace,
                plural="jobs",
                body=volcano_job,
            )
        except ApiException as e:
            if e.status == 404:
                # Volcano CRD not found - Volcano is not installed in the cluster
                error_message = (
                    "Volcano is not available in this Kubernetes cluster. "
                    "Distributed GPU jobs require Volcano to be installed. "
                    "Please contact your platform administrator to install Volcano or use a different execution profile."
                )
                logger.error(
                    "Failed to schedule Volcano job",
                    extra={"job_name": job_name, "namespace": self.namespace, "error_message": error_message},
                )
                # Clean up the configmap since we won't be creating the job
                delete_configmap(
                    core_v1=self._core_v1,
                    namespace=self.namespace,
                    name=configmap_name,
                )
                self._delete_step_network_policy(network_policy_name)
                return JobUpdate(
                    status=HelixJobStatus.ERROR,
                    error_details={
                        "message": error_message,
                        "reason": "VolcanoNotInstalled",
                    },
                )
            logger.exception(
                "Failed to create Volcano Job",
                extra={"job_name": job_name, "namespace": self.namespace, "error_message": e.reason},
            )
            self._delete_step_network_policy(network_policy_name)
            raise
        except Exception:
            logger.exception("Failed to create Volcano Job", extra={"job_name": job_name, "namespace": self.namespace})
            self._delete_step_network_policy(network_policy_name)
            raise
        logger.info("Scheduled job step with Volcano job", extra={"job_name": job_name, "namespace": self.namespace})
        uid = created.get("metadata", {}).get("uid") if isinstance(created, dict) else None
        if uid:
            adopt_step_configmap(
                self._core_v1,
                self.namespace,
                configmap_name,
                client.V1OwnerReference(api_version="batch.volcano.sh/v1alpha1", kind="Job", name=job_name, uid=uid),
            )
        if network_policy_name and uid:
            adopt_step_network_policy(
                self._networking_v1,
                self.namespace,
                network_policy_name,
                client.V1OwnerReference(api_version="batch.volcano.sh/v1alpha1", kind="Job", name=job_name, uid=uid),
            )
        return JobUpdate(
            status=HelixJobStatus.PENDING, status_details={"message": "Job scheduled with Volcano backend"}
        )

    def sync(
        self,
        step: HelixJobStepWithContext,
    ) -> JobUpdate:
        """Sync the Volcano job with the current step status."""

        volcano_job: dict | None = self.get_volcano_job_by_name(name_for_step(step))
        if step.status == HelixJobStatus.ACTIVE:
            if volcano_job is not None and (
                result := self.enforce_sync_ttl(
                    step,
                    step_ttl_seconds_active(step, self._execution_profile_config.ttl_seconds_active),
                    volcano_job,
                    before_active=False,
                )
            ):
                return result
            if (
                volcano_job is not None
                and _volcano_job_phase(volcano_job) not in VOLCANO_FINISHED_PHASES
                and self.check_step_is_stale(step)
            ):
                message = staleness_error_message(require_staleness_timeout_seconds(step))
                return self.sync_remove_job_with_status(
                    step,
                    HelixJobStatus.ERROR,
                    volcano_job,
                    status_details={"message": message},
                    error_details={"message": message},
                )
            return self.sync_active(step, volcano_job)
        elif step.status == HelixJobStatus.PENDING:
            if volcano_job is not None and (result := self.enforce_image_pull_ttl(step, volcano_job)):
                return result
            if volcano_job is not None and (
                result := self.enforce_sync_ttl(
                    step,
                    self._execution_profile_config.ttl_seconds_before_active,
                    volcano_job,
                    before_active=True,
                )
            ):
                return result
            return self.sync_pending(step, volcano_job)
        elif step.status == HelixJobStatus.CANCELLING:
            return self.sync_remove_job_with_status(step, HelixJobStatus.CANCELLED, volcano_job)
        elif step.status == HelixJobStatus.PAUSING:
            return self.sync_pausing(step, volcano_job)
        else:
            raise ValueError(f"Unhandled step status for sync: {step.status}")

    def sync_pausing(self, step: HelixJobStepWithContext, volcano_job: dict | None) -> JobUpdate:
        """Leave a pausing VolcanoJob running until it exits or the pause deadline passes.

        Exit 75 is a pause. Exit 0 means training finished. Any other exit is an error.
        The task containers are read on every tick, whatever the job's phase: a classic
        sidecar keeps the pod running after the task exits, so the job may never reach
        Completed or Failed on its own. Only when no task container is readable does
        the job's phase decide, with Completed as exit 0 and Failed or Terminated as exit 1.

        An exit counts when the task exited before the deadline, even if it is seen
        later. When the exit time is unreadable, the deadline is checked against now.
        A missing job has nothing left to stop, and a task that never started, for
        example in pods that cannot be scheduled, has nothing to save, so either way
        the step is paused, whatever the deadline.
        """
        if volcano_job is None:
            return JobUpdate(status=HelixJobStatus.PAUSED, status_details={"message": "Job is paused"})

        job_status = volcano_job.get("status") or {}
        phase = _volcano_job_phase(volcano_job)
        pods = list_pods_by_labels(self._core_v1, self.namespace, common_labels_for_step(step))
        digest_details = image_digest_updates(step.status_details, first_task_image_id(pods))
        running, exit_code = classify_task_containers(pods)
        if not running and exit_code is None and phase in VOLCANO_FINISHED_PHASES:
            exit_code = 0 if phase == "Completed" else 1
        live_pods = phase == "Running" or bool(job_status.get("running"))
        if exit_code is None and task_never_started(pods, workload_has_live_pods=live_pods):
            update_tasks_with_pause_outcome(
                self._nemo_client, self._core_v1, self.namespace, step, pods, HelixJobStatus.PAUSED, {}
            )
            self.terminate_job(volcano_job)
            return JobUpdate(status=HelixJobStatus.PAUSED, status_details={"message": UNSTARTED_PAUSE_MESSAGE})
        if not running and exit_code is not None and not pause_deadline_exceeded(step, now=last_task_exit_time(pods)):
            status, message, error_details = describe_paused_exit(exit_code)
            update_tasks_with_pause_outcome(
                self._nemo_client, self._core_v1, self.namespace, step, pods, status, error_details
            )
            if status == HelixJobStatus.PAUSED:
                self.terminate_job(volcano_job)
            return JobUpdate(
                status=status,
                status_details={"message": message, **digest_details},
                error_details=error_details or None,
            )
        if pause_deadline_exceeded(step):
            # Not sync_remove_job_with_status: it records each task by its pod's phase, so a
            # task still running would stay active.
            message = "Pause deadline exceeded"
            update_tasks_with_pause_outcome(
                self._nemo_client, self._core_v1, self.namespace, step, pods, HelixJobStatus.ERROR, {"message": message}
            )
            events = self.get_volcano_job_events(volcano_job)
            events.extend(self.get_volcano_pod_group_events(volcano_job))
            self.terminate_job(volcano_job)
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": message, "events": events},
                error_details={"message": message},
            )
        return JobUpdate(
            status=HelixJobStatus.PAUSING,
            status_details={"message": "Job is being paused", **digest_details},
        )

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
        jobs = self.get_volcano_job_list_by_labels(labels=KUBE_JOB_SELECTOR_LABELS)
        jobs_by_name = {job["metadata"]["name"]: job for job in jobs}
        labels_by_name = {name: job["metadata"].get("labels", {}) for name, job in jobs_by_name.items()}
        for name in self.cancelled_step_workloads(labels_by_name, on_progress):
            self.terminate_job(jobs_by_name.pop(name))
            if on_progress is not None:
                on_progress()
        for job in jobs_by_name.values():
            # Extract job_id and step_name from labels
            job_id = job.get("metadata", {}).get("labels", {}).get(JOB_ID_LABEL)
            attempt_id = job.get("metadata", {}).get("labels", {}).get(JOB_ATTEMPT_ID_LABEL)
            step_name = job.get("metadata", {}).get("labels", {}).get(JOB_STEP_NAME_LABEL)
            workspace_id = job.get("metadata", {}).get("labels", {}).get(JOB_WORKSPACE_ID_LABEL)

            # Cleanup jobs have similar labels but are of a different type, and cleanup on their own.
            job_type = job.get("metadata", {}).get("labels", {}).get(JOB_TYPE_LABEL)
            if job_type is not None and job_type != JOB_TYPE_JOB:
                continue

            # Skip jobs missing required labels (e.g. old or manually created); avoid calling the Jobs API with None.
            if not job_id or not step_name or not workspace_id:
                logger.warning(
                    "Skipping cleanup for Volcano job with missing labels (job_id, step_name, or workspace_id)",
                    extra={
                        "job_name": job.get("metadata", {}).get("name"),
                        "job_id": job_id,
                        "step_name": step_name,
                        "workspace_id": workspace_id,
                    },
                )
                continue

            # Verify the step is terminal before cleaning up, or that the job entity is gone (e.g. workspace deleted).
            # check_step_is_terminal returns True when terminal or when step entity is not found (404).
            if not self.check_step_is_terminal(
                job=job_id,
                step_name=step_name,
                workspace=workspace_id,
                attempt_id=attempt_id,
            ):
                logger.debug(
                    "Skipping cleanup for job as step is not in terminal state",
                    extra={"job_id": job_id, "step_name": step_name, "workspace_id": workspace_id},
                )
                continue

            status, _ = map_volcano_job_status_to_platform_status(job["status"])

            if self._execution_profile_config.cleanup_completed_jobs_immediately and status == HelixJobStatus.COMPLETED:
                uses_persistent_storage = (
                    job.get("metadata", {}).get("labels", {}).get(JOB_USES_PERSISTENT_STORAGE_LABEL) == "true"
                )
                if uses_persistent_storage and self._execution_profile_config.storage:
                    if self.check_job_persistent_storage_cleanup_allowed(
                        job=job_id,
                        step_name=step_name,
                        workspace=workspace_id,
                        attempt_id=attempt_id,
                    ):
                        logger.info(
                            "Cleaning up persistent storage for successful job",
                            extra={"workspace_id": workspace_id, "job_id": job_id},
                        )
                        cleanup_workload_persistent_storage(
                            namespace=self.namespace,
                            batch_v1=self._batch_v1,
                            pvc_name=self._execution_profile_config.storage.pvc_name,
                            workspace=workspace_id,
                            storage_key=job_id,
                            workload_labels=job["metadata"]["labels"],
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
                            extra={"workspace_id": workspace_id, "job_id": job_id, "step_name": step_name},
                        )

                logger.debug(
                    "Garbage collecting volcano job",
                    extra={"volcano_job_name": job["metadata"]["name"], "namespace": self.namespace},
                )
                self.terminate_job(job)
                continue

            if (
                self._execution_profile_config.cleanup_completed_jobs_immediately is False
                and status == HelixJobStatus.COMPLETED
            ) or status == HelixJobStatus.ERROR:
                # Check that the job has exceeded the configured TTL before being deleted from the kube cluster.
                last_transition_time_str = job["status"]["state"]["lastTransitionTime"]
                if (
                    datetime.datetime.fromisoformat(last_transition_time_str)
                    + datetime.timedelta(seconds=self._execution_profile_config.ttl_seconds_after_finished)
                ) < datetime.datetime.now(datetime.UTC):
                    if status == HelixJobStatus.COMPLETED:
                        uses_persistent_storage = (
                            job.get("metadata", {}).get("labels", {}).get(JOB_USES_PERSISTENT_STORAGE_LABEL) == "true"
                        )
                        if uses_persistent_storage and self._execution_profile_config.storage:
                            if self.check_job_persistent_storage_cleanup_allowed(
                                job=job_id,
                                step_name=step_name,
                                workspace=workspace_id,
                                attempt_id=attempt_id,
                            ):
                                logger.info(
                                    "Cleaning up persistent storage for successful volcano job",
                                    extra={"workspace_id": workspace_id, "job_id": job_id},
                                )
                                cleanup_workload_persistent_storage(
                                    namespace=self.namespace,
                                    batch_v1=self._batch_v1,
                                    pvc_name=self._execution_profile_config.storage.pvc_name,
                                    workspace=workspace_id,
                                    storage_key=job_id,
                                    workload_labels=job["metadata"]["labels"],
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
                                    "Skipping persistent storage cleanup for volcano job",
                                    extra={"workspace_id": workspace_id, "job_id": job_id, "step_name": step_name},
                                )

                    logger.debug(
                        "Garbage collecting volcano job",
                        extra={"volcano_job_name": job["metadata"]["name"], "namespace": self.namespace},
                    )
                    self.terminate_job(job)

    def get_volcano_job_events(self, job: dict) -> list[dict[str, Any]]:
        """Get events related to a Volcano Job."""
        job_name = job.get("metadata", {}).get("name", "")
        try:
            event_list = self._core_v1.list_namespaced_event(
                namespace=self.namespace,
                field_selector=build_event_field_selector(
                    kind="Job",
                    api_version="batch.volcano.sh/v1alpha1",
                    name=job_name,
                ),
            )
            events = []
            for event in event_list.items:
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
            return events
        except ApiException:
            logger.exception(
                "Error API fetching events for Volcano Job", extra={"job_name": job_name, "namespace": self.namespace}
            )
        except Exception:
            logger.exception(
                "Error fetching events for Volcano Job", extra={"job_name": job_name, "namespace": self.namespace}
            )
        return []

    def get_volcano_pod_group_events(self, job: dict) -> list[dict[str, Any]]:
        """Get events related to a Volcano PodGroup."""
        pod_group_name_prefix = job.get("metadata", {}).get("name", "")
        try:
            event_list = self._core_v1.list_namespaced_event(
                namespace=self.namespace,
                field_selector=build_event_field_selector(
                    kind="PodGroup",
                    api_version="scheduling.volcano.sh/v1beta1",
                ),
            )
            events = []
            for event in event_list.items:
                if event.involved_object.name.startswith(pod_group_name_prefix):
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
            return events
        except ApiException:
            logger.exception("Error API fetching events for Volcano PodGroups")
        except Exception:
            logger.exception("Error fetching events for Volcano PodGroups")
        return []

    def create_step_update(self, step: HelixJobStepWithContext, job: dict) -> JobUpdate:
        status, status_details = map_volcano_job_status_to_platform_status(job["status"])
        pods = list_pods_by_labels(self._core_v1, self.namespace, common_labels_for_step(step))
        status_details.update(image_digest_updates(step.status_details, first_task_image_id(pods)))
        status_details["events"] = self.get_volcano_job_events(job)
        status_details["events"].extend(self.get_volcano_pod_group_events(job))
        tasks_has_error = update_all_tasks(self._nemo_client, self._core_v1, self.namespace, step)
        if tasks_has_error:
            status = HelixJobStatus.ERROR
            if "message" not in status_details:
                status_details["message"] = "One or more tasks are in error state"
            else:
                status_details["message"] += "; One or more tasks are in error state"
        if self._workload_delegations.should_manage_step(step):
            target = self._workload_delegation_target_for_volcano_job(job)
            if target is not None:
                if status in HelixJobStatus.terminals():
                    self._workload_delegations.revoke_for_target(target)
                else:
                    self._workload_delegations.ensure_for_target(step, target)
        # A failed job ends Terminated: a pod failure or eviction terminates it rather than failing it.
        if status in HelixJobStatus.terminals() and _volcano_job_phase(job) in VOLCANO_FINISHED_PHASES:
            self._delete_step_network_policy(job.get("metadata", {}).get("name"))
        error_details = {"message": status_details["message"]} if status == HelixJobStatus.ERROR else {}
        return JobUpdate(status=status, status_details=status_details, error_details=error_details)

    def enforce_image_pull_ttl(self, step: HelixJobStepWithContext, volcano_job: dict) -> JobUpdate | None:
        """Fail a step whose image the kubelet has been retrying for too long.

        The decision is the same one the Kubernetes backend makes; only the
        teardown differs, so both share ``image_pull_backoff_failure``. Without
        this a Volcano job stuck on a bad reference waits out
        ``ttl_seconds_before_active`` and reports a scheduling timeout that
        never names the image.
        """
        message = image_pull_backoff_failure(
            self._core_v1,
            self.namespace,
            step,
            self._execution_profile_config.ttl_seconds_image_pull,
        )
        if message is None:
            return None

        return self.sync_remove_job_with_status(
            step,
            HelixJobStatus.ERROR,
            volcano_job,
            status_details={"message": message},
            error_details={"message": message},
        )

    def enforce_sync_ttl(
        self,
        step: HelixJobStepWithContext,
        ttl_seconds: int,
        volcano_job: dict,
        *,
        before_active: bool = False,
    ) -> JobUpdate | None:
        ttl_exceeded = (
            self.check_step_ttl_before_active(step, ttl_seconds)
            if before_active
            else self.check_step_ttl(step, ttl_seconds)
        )
        if not ttl_exceeded:
            return None
        phase = _volcano_job_phase(volcano_job)
        if phase in VOLCANO_FINISHED_PHASES:
            # The reconciler can reach a step long after Volcano finished its Job. Timing it out now
            # would delete the Job and replace its real outcome with a false timeout, so let the normal
            # sync record whether it completed or failed.
            logger.info(
                "Skipping TTL timeout for a Volcano Job that already finished",
                extra={"job_name": name_for_step(step), "namespace": self.namespace, "phase": phase},
            )
            return None
        return self.sync_remove_job_with_status(
            step,
            HelixJobStatus.ERROR,
            volcano_job,
            status_details={"message": f"Job timed out after reaching max TTL of {ttl_seconds} seconds"},
            error_details={"message": f"Job timed out after reaching max TTL of {ttl_seconds} seconds"},
        )

    def sync_active(self, step: HelixJobStepWithContext, job: dict | None) -> JobUpdate:
        job_name = name_for_step(step)
        if job is None:
            logger.error("Job not found: %s", job_name)
            self._workload_delegations.revoke_by_key(namespace=self.namespace, name=job_name)
            # Job was deleted
            return JobUpdate(status=HelixJobStatus.ERROR, error_details={"message": "Job not found"})
        else:
            return self.create_step_update(step, job)

    def sync_pending(self, step: HelixJobStepWithContext, job: dict | None) -> JobUpdate:
        if job is None:
            # Job doesn't exist yet
            return JobUpdate(status=HelixJobStatus.PENDING, status_details={"message": "Job not yet created"})
        else:
            return self.create_step_update(step, job)

    def sync_remove_job_with_status(
        self,
        step: HelixJobStepWithContext,
        stop_status: HelixJobStatus,
        job: dict | None,
        status_details: dict | None = None,
        error_details: dict | None = None,
    ) -> JobUpdate:
        if job is not None:
            # job has not yet been terminated
            update_all_tasks(self._nemo_client, self._core_v1, self.namespace, step)
            if status_details is None:
                status_details = {}
            events = self.get_volcano_job_events(job)
            events.extend(self.get_volcano_pod_group_events(job))
            status_details["events"] = events
            self.terminate_job(job)
            if error_details is not None:
                status = HelixJobStatus.ERROR
            else:
                status = step.status
            return JobUpdate(status=status, status_details=status_details, error_details=error_details)
        else:
            self._workload_delegations.revoke_by_key(namespace=self.namespace, name=name_for_step(step))
            # If the job was not found, then it has been successfully stopped and removed
            # Transition into terminal state
            return JobUpdate(status=stop_status)

    def terminate_job(self, job: dict):
        labels = job.get("metadata", {}).get("labels", {}) or {}
        if labels.get(JOB_MANAGED_BY_LABEL) != JOB_MANAGED_BY_JOBS_CONTROLLER:
            job_name = job.get("metadata", {}).get("name", "unknown")
            logger.warning(
                "Skipping delete of Volcano job (not managed by jobs-controller)",
                extra=dict(job_name=job_name, namespace=self.namespace),
            )
            return
        if job_name := job.get("metadata", {}).get("name"):
            target = self._workload_delegation_target_for_volcano_job(job)
            if target is not None:
                self._workload_delegations.revoke_for_target(target)
            try:
                self._custom_v1.delete_namespaced_custom_object(
                    group="batch.volcano.sh",
                    version="v1alpha1",
                    namespace=self.namespace,
                    plural="jobs",
                    name=job_name,
                    propagation_policy="Foreground",
                )
            except ApiException as e:
                if e.status == 404:
                    # Job or Volcano CRD not found - either already deleted or Volcano not installed
                    # This is acceptable since the goal is to remove the job
                    logger.debug(
                        "Volcano job not found during termination as already deleted or Volcano not available",
                        extra={"job_name": job_name, "namespace": self.namespace},
                    )
                else:
                    logger.error(
                        "Failed to delete Volcano job",
                        extra={"job_name": job_name, "namespace": self.namespace, "error_message": e.reason},
                    )
                    raise
            except Exception:
                logger.exception(
                    "Unexpected error deleting Volcano job", extra={"job_name": job_name, "namespace": self.namespace}
                )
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


def _volcano_job_phase(job: dict) -> str | None:
    return (job.get("status") or {}).get("state", {}).get("phase")


def map_volcano_job_status_to_platform_status(status: dict) -> tuple[HelixJobStatus, dict]:
    """Map Kubernetes job status to HelixJobStatus."""
    if status["state"]["phase"] == "Completed":
        return HelixJobStatus.COMPLETED, {"message": "Job completed successfully"}
    elif status["state"]["phase"] in ("Failed", "Terminating", "Terminated"):
        # The job-level policies terminate the job when a pod fails or is deleted.
        return HelixJobStatus.ERROR, {"message": "Job failed"}
    elif status["state"]["phase"] == "Running":
        return HelixJobStatus.ACTIVE, {"message": "Job is currently running"}
    else:
        return HelixJobStatus.PENDING, {"message": "Job is pending (not yet started)"}


def to_full_dict(obj: Any):
    """
    Recursively serialize a Kubernetes model object to a dict,
    including unset fields as None.

    This resolves issues where lists of objects do not have a .to_dict() method
    and thus are not serialized properly.
    """
    if obj is None:
        return None

    # If it's a list, recurse on each element
    if isinstance(obj, list):
        return [to_full_dict(x) for x in obj]

    # If it's a dict, recurse on values
    if isinstance(obj, dict):
        return {k: to_full_dict(v) for k, v in obj.items()}

    # If it's a Kubernetes model object (has attribute_map)
    if hasattr(obj, "attribute_map"):
        result = {}
        for attr, json_key in obj.attribute_map.items():
            value = getattr(obj, attr, None)
            result[json_key] = to_full_dict(value)
        return result

    # Primitive type
    return obj
