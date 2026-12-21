# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Constants
JOB_TASK_CLEANUP_PENDING_KEY = "task_cleanup_pending"
JOB_WORKSPACE_ID_LABEL = "nhx.nvidia.com/job_workspace_id"
JOB_ID_LABEL = "nhx.nvidia.com/job_id"
# The job entity's UUID. JOB_ID_LABEL holds the job name, which is unique only within a workspace and can be
# reused, so anything that admits or removes pods by job matches this instead. On step pods only: it is not one
# of the labels the controller finds a step's pods by, so pods an older controller created stay found.
JOB_UID_LABEL = "nhx.nvidia.com/job_uid"
JOB_ATTEMPT_ID_LABEL = "nhx.nvidia.com/job_attempt_id"
JOB_STEP_NAME_LABEL = "nhx.nvidia.com/job_step_name"
JOB_STEP_ID_LABEL = "nhx.nvidia.com/job_step_id"
JOB_TASK_ID_LABEL = "nhx.nvidia.com/job_task_id"
JOB_USES_PERSISTENT_STORAGE_LABEL = "nhx.nvidia.com/uses_persistent_storage"
JOB_CONTROLLER_INSTANCE_ID_LABEL = "nhx.nvidia.com/jobs_controller_instance_id"

JOB_TYPE_LABEL = "nhx.nvidia.com/job_type"
JOB_TYPE_JOB = "job"
JOB_TYPE_STORAGE_CLEANUP = "storage-cleanup"

JOB_MANAGED_BY_LABEL = "nhx.nvidia.com/managed_by"
JOB_MANAGED_BY_JOBS_CONTROLLER = "jobs-controller"

JOB_EXECUTION_BACKEND_LABEL = "nhx.nvidia.com/job_execution_backend"
JOB_EXECUTION_PROFILE_LABEL = "nhx.nvidia.com/job_execution_profile"

NEMO_JOB_TASK_CONTAINER_NAME = "nemo-job-task"
DEFAULT_PROVIDER = "cpu"
DEFAULT_PROFILE = "default"
DEFAULT_VOLUME_PERMISSIONS_IMAGE = "docker.io/library/busybox:stable"

KUBE_JOB_SELECTOR_LABELS = {
    "app": "nemo-job",
    JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
}

JOB_MULTINODE_NETWORKING_ANNOTATION = "nhx.nvidia.com/enable-multi-node-networking"
JOB_NUM_NODES_ANNOTATION = "nhx.nvidia.com/num-nodes"

# Multi-node jobs on the kubernetes_job backend: an indexed Job, for example under KAI Scheduler.
MULTI_NODE_MASTER_PORT = 23456  # the port Volcano's pytorch plugin is also given
JOB_COMPLETION_INDEX_KEY = "batch.kubernetes.io/job-completion-index"  # pod label (1.28+) and annotation
JOB_NAME_LABEL = "batch.kubernetes.io/job-name"
KAI_QUEUE_LABEL = "kai.scheduler/queue"  # KAI ignores other keys such as kai.scheduler/queue-name
KAI_PRIORITY_CLASS_LABEL = "priorityClassName"
# NVIDIA Run:ai treats every batch/v1 Job as preemptible whatever its priority class; this label on the Job and its
# pods is what makes the scheduler keep it (and stop it running over the queue's quota).
KAI_PREEMPTIBILITY_LABEL = "kai.scheduler/preemptibility"
KAI_NON_PREEMPTIBLE = "non-preemptible"
KAI_BATCH_MIN_MEMBER_ANNOTATION = "kai.scheduler/batch-min-member"  # PodGroup gang size; defaults to 1 for a Job
KAI_POD_GROUP_API_VERSION = "scheduling.run.ai/v2alpha2"

PAUSE_REQUESTED_AT = "pause_requested_at"
PAUSE_REASON = "pause_reason"
PAUSE_REASON_PREEMPTED = "preempted"
# Set when the user pauses a step the scheduler preempted, so it is not resumed automatically.
USER_PAUSED = "user_paused"
PREEMPTION_COUNT = "preemption_count"
RESUMED_AT = "resumed_at"
STOPPED_AT = "stopped_at"
STORAGE_RECLAIMED_AT = "storage_reclaimed_at"
# Written on a stopped step once the storage sweep has nothing left to do for it: the job's
# storage is queued for reclaim, the job has none, or a newer attempt owns it.
STORAGE_SWEPT_AT = "storage_swept_at"
IMAGE_DIGEST = "image_digest"
IMAGE_DIGEST_AT_SAVE = "image_digest_at_save"
# Step spec name whose image produced ``image_digest_at_save``. A rerun compares on that step only.
IMAGE_DIGEST_STEP = "image_digest_step"
IMAGE_DIGEST_WARNING = "image_digest_warning"
IMAGE_DIGEST_COMPARISON_SKIPPED = "image_digest_comparison_skipped"
# The result of comparing the resumed pod's image with the saved one, written once per resume.
IMAGE_COMPARISON_DETAILS = (IMAGE_DIGEST_WARNING, IMAGE_DIGEST_COMPARISON_SKIPPED)
RERUN_WARNING = "rerun_warning"
RESUMABLE = "resumable"
NON_RESUMABLE_REASON = "non_resumable_reason"
# In a task's error details: what the task found caused its own failure, such as an error rule's id.
ERROR_CAUSE = "cause"

# Progress copied onto a rerun. Pod status, pause clocks, and storage flags stay on the failed attempt.
RERUN_EXCLUDED_STATUS_DETAILS = frozenset(
    {
        RESUMABLE,
        NON_RESUMABLE_REASON,
        STORAGE_RECLAIMED_AT,
        PAUSE_REQUESTED_AT,
        RESUMED_AT,
        STOPPED_AT,
        IMAGE_DIGEST,
        IMAGE_DIGEST_WARNING,
        IMAGE_DIGEST_COMPARISON_SKIPPED,
        RERUN_WARNING,
        "events",
        "containers",
        "conditions",
        "exit_code",
        "message",
        "pid",
        "pgid",
        "subprocess_work_dir",
        "subprocess_persistent_storage_path",
        "name",
        "restart_count",
        "ready",
        "error",
    }
)
POD_PHASES = frozenset({"Pending", "Running", "Succeeded", "Failed", "Unknown"})
