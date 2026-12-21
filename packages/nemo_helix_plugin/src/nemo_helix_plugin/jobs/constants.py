# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

DEFAULT_TASK_STORAGE_PATH = "/var/run/scratch/task"
DEFAULT_JOB_STORAGE_PATH = "/var/run/scratch/job"
DEFAULT_CONFIG_STORAGE_PATH = "/var/run/scratch/config"

EPHEMERAL_TASK_STORAGE_PATH_ENVVAR = "NEMO_JOB_EPHEMERAL_TASK_STORAGE_PATH"
PERSISTENT_JOB_STORAGE_PATH_ENVVAR = "NEMO_JOB_PERSISTENT_JOB_STORAGE_PATH"
CONFIG_TASK_STORAGE_PATH_ENVVAR = "NEMO_JOB_STEP_CONFIG_STORAGE_PATH"

TASK_CONFIG_ENVVAR = "NHX_TASK_CONFIG"

NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR = "NEMO_JOB_STEP_CONFIG_FILE_PATH"
NEMO_JOB_STEP_CONFIG_FILE_NAME = "job_step_config.json"
DEFAULT_NEMO_JOB_STEP_CONFIG_FILE_PATH = f"{DEFAULT_CONFIG_STORAGE_PATH}/{NEMO_JOB_STEP_CONFIG_FILE_NAME}"

NEMO_JOB_ID_ENVVAR = "NEMO_JOB_ID"
# The platform job's entity ID. NEMO_JOB_ID holds the job name, which a later job can reuse.
NEMO_JOB_UID_ENVVAR = "NEMO_JOB_UID"
NEMO_JOB_ATTEMPT_ID_ENVVAR = "NEMO_JOB_ATTEMPT_ID"
NEMO_JOB_STEP_ENVVAR = "NEMO_JOB_STEP"
NEMO_JOB_TASK_ENVVAR = "NEMO_JOB_TASK"
NEMO_JOB_WORKSPACE_ENVVAR = "NEMO_JOB_WORKSPACE"
NEMO_JOB_FILESET_ENVVAR = "NEMO_JOB_FILESET"
# Folder inside the job's fileset that its artifacts nest under. Unset when the job owns the whole fileset.
NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR = "NEMO_JOB_ARTIFACT_BASE_PATH"

NEMO_JOB_SECRETS_ENVVAR = "NEMO_JOB_SECRETS"
NHX_JOB_LOG_SOURCE_ENVVAR = "NHX_JOB_LOG_SOURCE"
NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR = "NHX_JOB_LAUNCHER_APPLICATION_LOG_ENV"
NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT"
NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL_ENVVAR = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL"
NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE_ENVVAR = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE"
NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR = "NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID"
JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS = frozenset(
    {
        NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR,
        NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL_ENVVAR,
        NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE_ENVVAR,
        NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR,
    }
)
NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR = "NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT"

TERMINAL_EXIT_CODES = (0, 137)

# sysexits EX_TEMPFAIL. A pausable step exits with this after it writes its pause checkpoint.
PAUSE_EXIT_CODE = 75

# Hold SIGTERM for a pause when a scheduler can preempt the pod.
SIGTERM_MODE_ENVVAR = "NHX_SIGTERM_MODE"
SIGTERM_MODE_PAUSE = "pause"

# Default OpenShell job task image, and where every OpenShell job image carries the launcher.
OPENSHELL_JOB_TASK_IMAGE = "nhx-tasks-openshell"
OPENSHELL_JOB_LAUNCHER_PATH = "/tools/jobs-launcher"


def job_storage_subpath(workspace: str, job_id: str) -> str:
    """Path of a job's storage directory *relative to the job-storage PVC root*.

    The Kubernetes jobs backend mounts the shared PVC at the job storage path
    with this value as ``subPath``. Anything that needs to hand the same data to
    a second consumer that mounts the PVC itself — e.g. the GRPO Gym sandbox,
    which re-mounts the environment and dataset directories — must reproduce the
    layout exactly, so it lives here rather than being spelled out per call site.
    """
    return f"jobs/{workspace}/{job_id}"
