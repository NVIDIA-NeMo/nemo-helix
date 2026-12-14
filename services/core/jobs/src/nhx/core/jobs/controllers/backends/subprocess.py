# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import copy
import datetime
import json
import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from shutil import rmtree
from sys import executable as python_executable
from typing import Literal

from nemo_helix_plugin.auth import ServiceAttributes
from nemo_helix_plugin.client.constants import ACCESS_TOKEN_FILE_ENVVAR
from nemo_helix_plugin.jobs.types import HelixJobStepWithContext, HelixJobTaskUpdate
from nhx.common.auth import AuthContext
from nhx.common.auth.models import NHX_PRINCIPAL_ENVVAR
from nhx.common.config import get_platform_config
from nhx.common.jobs.constants import (
    CONFIG_TASK_STORAGE_PATH_ENVVAR,
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR,
    NEMO_JOB_ATTEMPT_ID_ENVVAR,
    NEMO_JOB_FILESET_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_SECRETS_ENVVAR,
    NEMO_JOB_STEP_CONFIG_FILE_NAME,
    NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR,
    NEMO_JOB_STEP_ENVVAR,
    NEMO_JOB_TASK_ENVVAR,
    NEMO_JOB_UID_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
    PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
)
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.app.lifecycle import describe_paused_exit, pause_deadline_exceeded
from nhx.core.jobs.app.providers import SubprocessExecutionProvider
from nhx.core.jobs.app.schemas import BaseExecutionProfile
from nhx.core.jobs.controllers.backends.base import (
    JobBackend,
    JobExecutionProfileConfig,
    JobUpdate,
    get_logs_endpoint_config_from_fileset,
    step_ttl_seconds_active,
    validate_step_environment,
)
from nhx.core.jobs.controllers.backends.subprocess_runtime import (
    SubprocessOtelLogger,
    create_otel_logger,
    inject_secret_env_vars,
    inject_subprocess_task_auth,
    refresh_subprocess_task_auth,
    start_log_capture,
    task_access_token_refresh_interval,
)
from pydantic import Field

logger = logging.getLogger(__name__)

SUBPROCESS_WORKDIR_STATUS_KEY = "subprocess_work_dir"
SUBPROCESS_PID_STATUS_KEY = "pid"
SUBPROCESS_PGID_STATUS_KEY = "pgid"
SUBPROCESS_PERSISTENT_STORAGE_STATUS_KEY = "subprocess_persistent_storage_path"
_MISSING_METADATA_PENDING_GRACE_SECONDS = 5
_TASK_ACCESS_TOKEN_FILE_NAME = ".nhx-access-token"
SUBPROCESS_INHERITED_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "VIRTUAL_ENV",
        # Preserve the operator's explicit Fabric adapter interpreter for jobs too.
        "ADAPTER_PYTHON",
        # A path on the build host, so operator-set like the rest of this list.
        "NEMO_AGENTS_WHEEL",
        # The documented platform opt-out. Without it, jobs such as Data Designer fall back to
        # telemetry on even when the operator has turned it off.
        "NEMO_TELEMETRY_ENABLED",
    }
)

_ERR_COMMAND_REQUIRED = "subprocess requires command to be set"


class SubprocessJobExecutionProfileConfig(JobExecutionProfileConfig):
    max_active_jobs: int = Field(
        default=8,
        ge=1,
        description="Maximum number of jobs admitted to run concurrently on this executor.",
    )
    working_directory: str = Field(
        default="/tmp/nhx-subprocess-jobs",
        description="Root directory for subprocess job state, config, storage, and logs.",
    )
    graceful_shutdown_timeout_seconds: int = Field(
        default=10,
        description="How long to wait after SIGTERM before force killing the process group.",
    )
    cleanup_completed_jobs_immediately: bool = Field(
        default=False,
        description="Keep subprocess working directories by default so runs remain inspectable.",
    )


class SubprocessJobExecutionProfile(BaseExecutionProfile):
    provider: Literal["subprocess"] = "subprocess"
    backend: Literal["subprocess"] = "subprocess"
    config: SubprocessJobExecutionProfileConfig = Field(
        default_factory=SubprocessJobExecutionProfileConfig,
        description="Additional configuration for the subprocess executor",
    )

    @property
    def supports_persistent_storage(self) -> bool:
        return True


@dataclass(frozen=True)
class SubprocessProcessKey:
    workspace: str
    job: str
    attempt_id: str
    step: str


@dataclass
class SubprocessProcessMetadata:
    task_id: str
    process: subprocess.Popen[str]
    work_dir: Path
    log_path: Path
    persistent_dir: Path
    otel_logger: SubprocessOtelLogger | None = None
    closed_logs: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)
    log_threads: list[threading.Thread] = field(default_factory=list)
    # Set when the child holds a rotatable delegated token: its env (to re-derive the principal) and file.
    task_auth_env: dict[str, str] | None = None
    task_auth_token_file: Path | None = None
    # The step's grant at start; every refresh signs this snapshot, never a later auth context.
    task_auth_service_attributes: ServiceAttributes = field(default_factory=dict)
    # The step's Job and attempt at start; every refresh signs these, never values from the env.
    task_auth_job_id: str | None = None
    task_auth_attempt_id: str | None = None
    task_auth_declared_secrets: list[str] = field(default_factory=list)
    task_auth_refreshed_at: float = field(default_factory=time.monotonic)


class SubprocessProcessRegistry:
    def __init__(self) -> None:
        self._processes: dict[SubprocessProcessKey, SubprocessProcessMetadata] = {}
        self._lock = threading.Lock()

    def values(self) -> list[SubprocessProcessMetadata]:
        with self._lock:
            return list(self._processes.values())

    def items(self) -> list[tuple[SubprocessProcessKey, SubprocessProcessMetadata]]:
        with self._lock:
            return list(self._processes.items())

    def get(self, key: SubprocessProcessKey) -> SubprocessProcessMetadata | None:
        with self._lock:
            return self._processes.get(key)

    def set(self, key: SubprocessProcessKey, metadata: SubprocessProcessMetadata) -> None:
        with self._lock:
            self._processes[key] = metadata

    def pop(self, key: SubprocessProcessKey) -> None:
        with self._lock:
            self._processes.pop(key, None)

    def is_empty(self) -> bool:
        with self._lock:
            return not self._processes


class SubprocessJobBackend(JobBackend[SubprocessExecutionProvider, SubprocessJobExecutionProfileConfig]):
    BACKEND_NAME = "subprocess"

    def init(self) -> None:
        self._root_dir = Path(self._execution_profile_config.working_directory)
        self._root_dir.mkdir(parents=True, exist_ok=True)
        self._process_registry = SubprocessProcessRegistry()
        self._remove_orphaned_task_tokens()

    def _remove_orphaned_task_tokens(self) -> None:
        # The registry is in memory, so after a restart nothing refreshes or removes the token files of
        # the previous run's processes. Layout: <workspace>/<job>/<attempt>/<step>/<task>/config/<file>.
        for token_file in self._root_dir.glob(f"*/*/*/*/*/config/{_TASK_ACCESS_TOKEN_FILE_NAME}"):
            try:
                token_file.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to remove orphaned subprocess task access token file", exc_info=True)

    def shutdown(self) -> None:
        for metadata in self._process_registry.values():
            self._terminate_process(metadata, force=True)
            self._remove_task_auth_token_file(metadata)
            self._finish_logs(metadata)

    def schedule(self, executor_config: SubprocessExecutionProvider, step: HelixJobStepWithContext) -> JobUpdate:
        if not executor_config.command:
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": _ERR_COMMAND_REQUIRED},
                error_details={"message": _ERR_COMMAND_REQUIRED},
            )

        key = SubprocessProcessKey(step.workspace, step.job, str(step.attempt_id), step.name)
        existing = self._process_registry.get(key)
        if existing is not None and existing.process.poll() is None:
            return JobUpdate(
                status=HelixJobStatus.PENDING,
                status_details={
                    "message": "Subprocess already running",
                    **self._task_status_details(existing),
                },
            )

        # One copy of the step's grant for the first mint and every refresh.
        service_attributes = _service_attributes(step)
        env, task_id, work_dir, log_path, persistent_dir = self._prepare_runtime(step, service_attributes)
        command = self._build_command(executor_config, env.get("VIRTUAL_ENV"))
        log_extra = {
            "command": command,
            "path": env.get("PATH"),
            "virtual_env": env.get("VIRTUAL_ENV"),
        }
        try:
            logger.debug("Starting subprocess job task", extra=log_extra)
            process = subprocess.Popen(
                command,
                cwd=work_dir,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            self._cleanup_failed_startup_dirs(work_dir, persistent_dir)
            message = f"Failed to start subprocess: executable not found: {command[0]}"
            logger.exception(message, extra=log_extra)
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": message},
                error_details={"message": message, "error": str(exc)},
            )
        except Exception as exc:
            self._cleanup_failed_startup_dirs(work_dir, persistent_dir)
            message = f"Failed to start subprocess: {exc}"
            logger.exception(message)
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": message},
                error_details={"message": message},
            )

        try:
            otel_logger = create_otel_logger(
                env=env,
                workspace=step.workspace,
                job=step.job,
                attempt_id=str(step.attempt_id),
                step=step.name,
                task_id=task_id,
            )
        except Exception as exc:
            self._terminate_process_group(process, force=True)
            self._cleanup_failed_startup_dirs(work_dir, persistent_dir)
            message = f"Failed to initialize subprocess runtime: {exc}"
            logger.exception(message)
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": message},
                error_details={"message": message},
            )

        metadata = SubprocessProcessMetadata(
            task_id=task_id,
            process=process,
            work_dir=work_dir,
            log_path=log_path,
            persistent_dir=persistent_dir,
            otel_logger=otel_logger,
            task_auth_env={name: value for name, value in env.items() if name == NHX_PRINCIPAL_ENVVAR},
            task_auth_token_file=Path(env[ACCESS_TOKEN_FILE_ENVVAR]) if ACCESS_TOKEN_FILE_ENVVAR in env else None,
            task_auth_service_attributes=service_attributes,
            task_auth_job_id=step.job_id,
            task_auth_attempt_id=str(step.attempt_id),
            task_auth_declared_secrets=_declared_secrets(step),
        )
        self._process_registry.set(key, metadata)

        self._start_log_capture(step, metadata, "stdout")
        self._start_log_capture(step, metadata, "stderr")

        status_details = {"message": "Subprocess scheduled", **self._task_status_details(metadata)}
        self._jobs.update_attempt_step_task(
            name=metadata.task_id,
            workspace=step.workspace,
            job=step.job,
            attempt=step.attempt_id,
            step=step.name,
            body=HelixJobTaskUpdate(
                status=HelixJobStatus.PENDING,
                status_details=status_details,
                error_details={},
            ),
        )

        return JobUpdate(status=HelixJobStatus.PENDING, status_details=status_details)

    def sync(self, step: HelixJobStepWithContext) -> JobUpdate:
        key = SubprocessProcessKey(step.workspace, step.job, str(step.attempt_id), step.name)
        metadata = self._process_registry.get(key)

        if metadata is None:
            if step.status == HelixJobStatus.CANCELLING:
                return JobUpdate(
                    status=HelixJobStatus.CANCELLED,
                    status_details={"message": "Subprocess not found, job cancelled"},
                )
            if step.status == HelixJobStatus.PAUSING:
                # Nothing is running, so there is nothing for the pause deadline to stop.
                return JobUpdate(
                    status=HelixJobStatus.PAUSED,
                    status_details={"message": "Subprocess not found, job paused"},
                )
            task_fallback = self._get_task_fallback_update(step)
            if task_fallback is not None:
                return task_fallback
            if step.status == HelixJobStatus.PENDING and not self._pending_step_missing_metadata_is_stale(step):
                # Stopgap only: the subprocess backend keeps execution metadata in controller
                # memory, while step/task state is persisted in the jobs database. Those two
                # sources of truth are not fully synchronized today because subprocess was not
                # originally designed around durable jobs-backed execution state. That means a
                # step can already be visible in the database as pending before this backend has
                # registered local subprocess metadata for it. Keep the step pending briefly
                # instead of failing it. The real fix is to move subprocess onto properly
                # serialized, jobs-backed state so reconciliation does not depend on process-local
                # memory.
                return JobUpdate(
                    status=HelixJobStatus.PENDING,
                    status_details=step.status_details or {"message": "Awaiting subprocess metadata"},
                    error_details=step.error_details or {},
                )
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                error_details={"message": "Local subprocess metadata not found"},
            )

        if step.status == HelixJobStatus.CANCELLING and metadata.process.poll() is None:
            self._terminate_process(metadata)

        # A process still running at the pause deadline is stopped and fails the step. One that
        # already exited stopped on its own: this backend sees an exit within one tick, so its
        # exit code decides below, as it would have a tick earlier.
        if step.status == HelixJobStatus.PAUSING and pause_deadline_exceeded(step) and metadata.process.poll() is None:
            message = "Pause deadline exceeded"
            self._terminate_process(metadata, force=True)
            self._remove_task_auth_token_file(metadata)
            self._finish_logs(metadata)
            self._update_task(
                step,
                metadata,
                HelixJobStatus.ERROR,
                {"message": message, **self._task_status_details(metadata)},
                {"message": message},
                self._tail_log_file(metadata.log_path),
            )
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": message},
                error_details={"message": message},
            )

        self._refresh_task_auth(metadata)

        # The TTL bounds running time. A pausing step is bounded by its pause deadline, and a
        # cancelling step was just terminated above, so neither is timed out here. A step stays
        # pending until the first sync after schedule(), but its process is already running, so
        # the active TTL applies rather than the before-active one. A process that has exited is
        # not timed out: its exit code decides.
        exited = metadata.process.poll() is not None
        if exited:
            self._remove_task_auth_token_file(metadata)
        if step.status not in (HelixJobStatus.ACTIVE, HelixJobStatus.PENDING) or exited:
            return self._create_step_update(step, metadata)
        ttl_seconds = step_ttl_seconds_active(step, self._execution_profile_config.ttl_seconds_active)
        if self.check_step_ttl(step, ttl_seconds):
            if not self._terminate_process(metadata, force=True):
                if metadata.process.poll() is not None:
                    self._remove_task_auth_token_file(metadata)
                return self._create_step_update(step, metadata)
            message = f"Job timed out after reaching max TTL of {ttl_seconds} seconds"
            self._finish_logs(metadata)
            self._remove_task_auth_token_file(metadata)
            self._update_task(
                step,
                metadata,
                HelixJobStatus.ERROR,
                {"message": message, **self._task_status_details(metadata)},
                {"message": message},
                self._tail_log_file(metadata.log_path),
            )
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={"message": message},
                error_details={"message": message},
            )

        return self._create_step_update(step, metadata)

    @staticmethod
    def _remove_task_auth_token_file(metadata: SubprocessProcessMetadata) -> None:
        if metadata.task_auth_token_file is None:
            return
        try:
            metadata.task_auth_token_file.unlink(missing_ok=True)
            metadata.task_auth_token_file = None
        except OSError:
            logger.warning("Failed to remove subprocess task access token file", exc_info=True)

    def _refresh_task_auth(self, metadata: SubprocessProcessMetadata) -> None:
        if metadata.task_auth_token_file is None or metadata.task_auth_env is None:
            return
        if metadata.process.poll() is not None:
            # Nothing reads the token any more and it would otherwise sit on disk until job cleanup.
            self._remove_task_auth_token_file(metadata)
            return
        if time.monotonic() - metadata.task_auth_refreshed_at < task_access_token_refresh_interval():
            return
        try:
            refreshed = refresh_subprocess_task_auth(
                metadata.task_auth_env,
                metadata.task_auth_token_file,
                metadata.task_auth_service_attributes,
                task_id=metadata.task_id,
                job_id=metadata.task_auth_job_id,
                attempt_id=metadata.task_auth_attempt_id,
                declared_secrets=metadata.task_auth_declared_secrets,
            )
        except Exception:
            # Keep the stale token: the old one stays valid until it expires and the next tick retries.
            logger.warning("Failed to refresh subprocess task access token", exc_info=True)
            return
        if refreshed:
            metadata.task_auth_refreshed_at = time.monotonic()
        else:
            logger.warning("Subprocess task access token was not refreshed: no token could be minted")

    def reclaim_persistent_storage(self, workspace: str, job: str) -> bool:
        try:
            rmtree(self._root_dir / workspace / job)
        except FileNotFoundError:
            pass
        return True

    def cleanup_steps(self, on_progress: Callable[[], None] | None = None) -> None:
        for key, metadata in self._process_registry.items():
            if metadata.process.poll() is None:
                continue

            step = self.get_step_safe(
                job=key.job,
                step_name=key.step,
                workspace=key.workspace,
                attempt_id=key.attempt_id,
            )
            should_cleanup = step is None
            if step is not None and step.status in ("cancelled", "error", "completed"):
                should_cleanup = self._execution_profile_config.cleanup_completed_jobs_immediately
                if not should_cleanup and step.updated_at is not None:
                    updated_at = step.updated_at
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=datetime.timezone.utc)
                    expires_at = updated_at + datetime.timedelta(
                        seconds=self._execution_profile_config.ttl_seconds_after_finished
                    )
                    should_cleanup = expires_at < datetime.datetime.now(datetime.timezone.utc)

            if should_cleanup:
                rmtree(metadata.work_dir, ignore_errors=True)
                self._process_registry.pop(key)

    def _get_task_fallback_update(self, step: HelixJobStepWithContext) -> JobUpdate | None:
        try:
            tasks = self._jobs.list_attempt_step_tasks(
                step=step.name,
                job=step.job,
                attempt=step.attempt_id,
                workspace=step.workspace,
            ).data()
        except Exception:
            logger.warning(
                "Failed to fetch tasks for subprocess metadata fallback",
                extra={"job": step.job, "step": step.name, "workspace": step.workspace},
            )
            return None

        if not tasks.data:
            return None

        latest_task = max(
            tasks.data,
            key=lambda task: (
                task.updated_at or task.created_at or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
            ),
        )
        # schedule() records PENDING after launch. If the controller restarts before the first
        # sync and the session leader is already gone, report ERROR directly from PENDING.
        if latest_task.status in (HelixJobStatus.PENDING, HelixJobStatus.ACTIVE) and self._session_leader_is_gone(
            latest_task.status_details
        ):
            message = "Local subprocess exited without a recorded result"
            return JobUpdate(
                status=HelixJobStatus.ERROR,
                status_details={**latest_task.status_details, "message": message},
                error_details={"message": message},
            )
        return JobUpdate(
            status=latest_task.status,
            status_details=latest_task.status_details,
            error_details=latest_task.error_details or {},
        )

    @staticmethod
    def _session_leader_is_gone(status_details: dict) -> bool:
        # schedule() starts a new session on the local host. Its leader cannot change sessions.
        # A reused PID in a different session therefore cannot be our process. A reused PID that
        # also leads a session is ambiguous: don't fail the step or signal an unowned process.
        pid = status_details.get(SUBPROCESS_PID_STATUS_KEY)
        pgid = status_details.get(SUBPROCESS_PGID_STATUS_KEY)
        if type(pid) is not int or type(pgid) is not int or pid <= 0 or pid != pgid:
            return False
        try:
            return os.getsid(pid) != pid
        except ProcessLookupError:
            return True
        except (OSError, OverflowError):
            # A permission error (or an unrepresentable stored PID) is not evidence of exit.
            return False

    @staticmethod
    def _pending_step_missing_metadata_is_stale(step: HelixJobStepWithContext) -> bool:
        anchor = step.updated_at or step.created_at
        if anchor is None:
            return True
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=datetime.timezone.utc)
        return (anchor + datetime.timedelta(seconds=_MISSING_METADATA_PENDING_GRACE_SECONDS)) < datetime.datetime.now(
            datetime.timezone.utc
        )

    @staticmethod
    def _cleanup_failed_startup_dirs(work_dir: Path, persistent_dir: Path) -> None:
        rmtree(work_dir, ignore_errors=True)
        # Drop empty attempt and step directories. Leave job storage in place when
        # a previous attempt already wrote into it.
        for path in (
            work_dir.parent,
            work_dir.parent.parent,
            persistent_dir,
            persistent_dir.parent,
            persistent_dir.parent.parent,
        ):
            try:
                path.rmdir()
            except OSError:
                pass

    def _prepare_runtime(
        self, step: HelixJobStepWithContext, service_attributes: ServiceAttributes
    ) -> tuple[dict[str, str], str, Path, Path, Path]:
        task_id = f"task-{uuid.uuid4().hex}"
        spec = step.step_spec
        if spec and spec.environment:
            validate_step_environment(spec.environment, source="Job step environment keys")
        job_dir = self._root_dir / step.workspace / step.job
        job_attempt_dir = job_dir / str(step.attempt_id)
        work_dir = job_attempt_dir / step.name / task_id
        config_dir = work_dir / "config"
        ephemeral_dir = work_dir / "scratch"
        # Persistent storage is per job so a resume or rerun finds the checkpoint.
        persistent_dir = job_dir / "job-storage"
        config_dir.mkdir(parents=True, exist_ok=True)
        ephemeral_dir.mkdir(parents=True, exist_ok=True)
        persistent_dir.mkdir(parents=True, exist_ok=True)

        config_path = config_dir / NEMO_JOB_STEP_CONFIG_FILE_NAME
        config_path.write_text(json.dumps(spec.config if spec else {}), encoding="utf-8")
        log_path = work_dir / "task.log.jsonl"
        log_path.touch()

        platform_config = get_platform_config()
        otlp_logs_endpoint = get_logs_endpoint_config_from_fileset(
            platform_config,
            step.workspace,
            step.fileset,
            loopback_address="localhost",
            artifact_base_path=step.artifact_base_path,
        )
        env = {name: value for name, value in os.environ.items() if name in SUBPROCESS_INHERITED_ENV_ALLOWLIST}
        env.update(self._execution_profile_config.env)
        env.update(
            {
                NEMO_JOB_ID_ENVVAR: step.job,
                NEMO_JOB_ATTEMPT_ID_ENVVAR: str(step.attempt_id),
                NEMO_JOB_STEP_ENVVAR: step.name,
                NEMO_JOB_TASK_ENVVAR: task_id,
                NEMO_JOB_WORKSPACE_ENVVAR: step.workspace,
                NEMO_JOB_FILESET_ENVVAR: step.fileset,
                NEMO_JOB_ARTIFACT_BASE_PATH_ENVVAR: step.artifact_base_path or "",
                **({NEMO_JOB_UID_ENVVAR: step.job_id} if step.job_id else {}),
                EPHEMERAL_TASK_STORAGE_PATH_ENVVAR: str(ephemeral_dir),
                CONFIG_TASK_STORAGE_PATH_ENVVAR: str(config_dir),
                PERSISTENT_JOB_STORAGE_PATH_ENVVAR: str(persistent_dir),
                NEMO_JOB_STEP_CONFIG_FILE_PATH_ENVVAR: str(config_path),
                NEMO_JOB_SECRETS_ENVVAR: self.get_secrets_environment_variable_for_injection(step),
            }
        )
        env.update(otlp_logs_endpoint.to_env())

        if spec and spec.environment:
            for envvar in spec.environment:
                if envvar.value is None:
                    continue
                if envvar.name == PERSISTENT_JOB_STORAGE_PATH_ENVVAR:
                    logger.debug(
                        "Overriding subprocess job storage env var",
                        extra={"env_var": envvar.name, "replacement_path": str(persistent_dir)},
                    )
                    env[envvar.name] = str(persistent_dir)
                elif envvar.name == EPHEMERAL_TASK_STORAGE_PATH_ENVVAR:
                    logger.debug(
                        "Overriding subprocess job storage env var",
                        extra={"env_var": envvar.name, "replacement_path": str(ephemeral_dir)},
                    )
                    env[envvar.name] = str(ephemeral_dir)
                else:
                    env[envvar.name] = envvar.value

        env.update(platform_config.to_shared_envvars(loopback_address="localhost"))

        if step.auth_context:
            auth_context = AuthContext.model_validate(step.auth_context.model_dump(mode="python", exclude_none=True))
            principal = auth_context.to_principal()
            env.update(principal.get_env_var())

        # The token file goes last: nothing after it can fail and leave it behind on a step that never registers.
        inject_secret_env_vars(env)
        # The Job and attempt come from the step: its environment, applied above, can set NEMO_JOB_UID.
        inject_subprocess_task_auth(
            env,
            config_dir / _TASK_ACCESS_TOKEN_FILE_NAME,
            service_attributes,
            task_id=task_id,
            job_id=step.job_id,
            attempt_id=str(step.attempt_id),
            declared_secrets=_declared_secrets(step),
        )
        return env, task_id, work_dir, log_path, persistent_dir

    @staticmethod
    def _resolve_in_bin(name: str, bin_dir: Path) -> str | None:
        candidate = bin_dir / name
        if os.access(candidate, os.X_OK):
            return str(candidate)
        return None

    @staticmethod
    def _build_command(executor_config: SubprocessExecutionProvider, virtual_env: str | None) -> list[str]:
        command = executor_config.command
        if not command:
            raise ValueError(_ERR_COMMAND_REQUIRED)
        # The platform venv's bin directory holds both its interpreter and its console
        # scripts, but is not guaranteed to be on the inherited PATH on source/host
        # deploys. Prefer VIRTUAL_ENV when set, else fall back to the controller's own
        # interpreter dir -- which IS the venv bin even when launched directly (e.g.
        # `.venv/bin/nemo-helix` with no activation, where VIRTUAL_ENV is unset).
        bin_dir = Path(virtual_env) / "bin" if virtual_env else Path(python_executable).parent
        if command[0] in {"python", "python3"}:
            venv_python = SubprocessJobBackend._resolve_in_bin("python", bin_dir)
            return [venv_python or python_executable, *command[1:]]
        # Resolve a bare console-script name against the venv bin before falling back to
        # a bare PATH lookup; a command carrying a path separator is left untouched.
        if os.sep not in command[0] and (os.altsep is None or os.altsep not in command[0]):
            venv_script = SubprocessJobBackend._resolve_in_bin(command[0], bin_dir)
            if venv_script is not None:
                return [venv_script, *command[1:]]
        return command

    def _start_log_capture(
        self,
        step: HelixJobStepWithContext,
        metadata: SubprocessProcessMetadata,
        stream_name: str,
    ) -> None:
        thread = start_log_capture(
            metadata.process.stdout if stream_name == "stdout" else metadata.process.stderr,
            log_path=metadata.log_path,
            log_lock=metadata.lock,
            otel_logger=metadata.otel_logger,
            stream_name=stream_name,
            job=step.job,
            step=step.name,
            task_id=metadata.task_id,
        )
        if thread is not None:
            metadata.log_threads.append(thread)

    def _create_step_update(self, step: HelixJobStepWithContext, metadata: SubprocessProcessMetadata) -> JobUpdate:
        status, status_details, error_details, error_stack = self._map_process_status(step, metadata)
        self._update_task(step, metadata, status, status_details, error_details, error_stack)
        return JobUpdate(status=status, status_details=status_details, error_details=error_details)

    def _map_process_status(
        self, step: HelixJobStepWithContext, metadata: SubprocessProcessMetadata
    ) -> tuple[HelixJobStatus, dict, dict, str]:
        exit_code = metadata.process.poll()
        status_details = self._task_status_details(metadata)
        error_details: dict[str, str] = {}
        error_stack = ""

        if exit_code is None:
            if step.status == HelixJobStatus.CANCELLING:
                return HelixJobStatus.CANCELLING, {"message": "Job is cancelling", **status_details}, {}, ""
            if step.status == HelixJobStatus.PAUSING:
                return HelixJobStatus.PAUSING, {"message": "Job is pausing", **status_details}, {}, ""
            return HelixJobStatus.ACTIVE, {"message": "Job is running", **status_details}, {}, ""

        self._finish_logs(metadata)
        status_details["exit_code"] = exit_code
        # Check pausing/cancelling before treating a non-zero exit as an error.
        # The process was killed as part of pause/cancel — the exit code is expected.
        if step.status == HelixJobStatus.PAUSING:
            status, message, error_details = describe_paused_exit(
                exit_code, paused_message=f"Job paused with exit code {exit_code}"
            )
            if status == HelixJobStatus.ERROR:
                error_stack = self._tail_log_file(metadata.log_path)
            return status, {"message": message, **status_details}, error_details, error_stack
        if step.status == HelixJobStatus.CANCELLING:
            return (
                HelixJobStatus.CANCELLED,
                {"message": f"Job was cancelled with exit code {exit_code}", **status_details},
                {},
                "",
            )
        if exit_code == 0:
            return (
                HelixJobStatus.COMPLETED,
                {"message": f"Job completed successfully with exit code {exit_code}", **status_details},
                {},
                "",
            )

        error_stack = self._tail_log_file(metadata.log_path)
        error_details = {"message": f"Job exited with code {exit_code}"}
        return (
            HelixJobStatus.ERROR,
            {"message": f"Job exited with code {exit_code}", **status_details},
            error_details,
            error_stack,
        )

    def _update_task(
        self,
        step: HelixJobStepWithContext,
        metadata: SubprocessProcessMetadata,
        status: HelixJobStatus,
        status_details: dict,
        error_details: dict,
        error_stack: str = "",
    ) -> None:
        self._jobs.update_attempt_step_task(
            name=metadata.task_id,
            workspace=step.workspace,
            job=step.job,
            attempt=step.attempt_id,
            step=step.name,
            body=HelixJobTaskUpdate(
                status=status,
                status_details=status_details,
                error_details=error_details,
                error_stack=error_stack,
            ),
        )

    @staticmethod
    def _task_status_details(metadata: SubprocessProcessMetadata) -> dict[str, str | int]:
        details: dict[str, str | int] = {
            SUBPROCESS_WORKDIR_STATUS_KEY: str(metadata.work_dir),
            SUBPROCESS_PERSISTENT_STORAGE_STATUS_KEY: str(metadata.persistent_dir),
            SUBPROCESS_PID_STATUS_KEY: metadata.process.pid,
        }
        try:
            details[SUBPROCESS_PGID_STATUS_KEY] = os.getpgid(metadata.process.pid)
        except ProcessLookupError:
            pass
        return details

    def _terminate_process(self, metadata: SubprocessProcessMetadata, force: bool = False) -> bool:
        """Signal the process group. Return False when no signal was sent because it had already exited."""
        if metadata.process.poll() is not None:
            return False
        signalled = self._terminate_process_group(metadata.process, force=force)
        timeout = 5 if force else self._execution_profile_config.graceful_shutdown_timeout_seconds
        try:
            metadata.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if not force:
                return self._terminate_process(metadata, force=True)
            logger.exception("Subprocess did not exit after SIGKILL", extra={"pid": metadata.process.pid})
        return signalled

    @staticmethod
    def _terminate_process_group(process: subprocess.Popen[str], force: bool = False) -> bool:
        """Signal the process group. Return False when no signal was sent."""
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(os.getpgid(process.pid), sig)
        except ProcessLookupError:
            return False
        except Exception:
            logger.exception("Failed to signal subprocess group", extra={"pid": process.pid})
            try:
                process.send_signal(sig)
            except ProcessLookupError:
                return False
            except Exception:
                logger.exception("Failed to signal subprocess", extra={"pid": process.pid})
                return False
        return True

    def _finish_logs(self, metadata: SubprocessProcessMetadata) -> None:
        for thread in metadata.log_threads:
            if thread.is_alive():
                thread.join(timeout=5)
        with metadata.lock:
            if metadata.closed_logs:
                return
            if metadata.otel_logger is not None:
                metadata.otel_logger.close()
            metadata.closed_logs = True

    @staticmethod
    def _tail_log_file(log_path: Path, max_chars: int = 2048) -> str:
        if not log_path.exists():
            return ""
        text = log_path.read_text(encoding="utf-8")
        if len(text) <= max_chars:
            return text
        return text[-max_chars:]


def _declared_secrets(step: HelixJobStepWithContext) -> list[str]:
    return step.step_spec.declared_secrets(step.workspace) if step.step_spec else []


def _service_attributes(step: HelixJobStepWithContext) -> ServiceAttributes:
    """The step's grant, from the auth context the controller built the step with."""
    return copy.deepcopy(step.auth_context.service_attributes) if step.auth_context is not None else {}
