# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import io
import json
import tarfile
import uuid
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import ANY, MagicMock, PropertyMock, patch

import httpx
import pytest
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from nemo_helix_plugin.capabilities import ProbeResult
from nemo_helix_plugin.client.errors import NotFoundError as ClientNotFoundError
from nemo_helix_plugin.jobs.constants import (
    JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS,
    NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR,
    NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL_ENVVAR,
    NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
    NHX_JOB_LOG_SOURCE_ENVVAR,
)
from nemo_helix_plugin.jobs.types import AuthContext as JobStepAuthContext
from nhx.common.auth import (
    NHX_PRINCIPAL_ENVVAR,
    AuthContext,
    Principal,
    WorkloadDelegationEntity,
    docker_delegation_name,
    parse_opaque_docker_proof_token,
    verify_opaque_docker_proof_token_hash,
)
from nhx.common.config import HelixConfig
from nhx.common.docker.gpu_pool import DockerGPUPool
from nhx.common.jobs.constants import (
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_FILESET_ENVVAR,
    NEMO_JOB_ID_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
    PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
)
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.observability.otel import settings as otel_settings
from nhx.core.jobs.api.v2.jobs.schemas import HelixJobStepWithContext
from nhx.core.jobs.app.constants import (
    JOB_ATTEMPT_ID_LABEL,
    JOB_CONTROLLER_INSTANCE_ID_LABEL,
    JOB_EXECUTION_BACKEND_LABEL,
    JOB_EXECUTION_PROFILE_LABEL,
    JOB_ID_LABEL,
    JOB_MANAGED_BY_JOBS_CONTROLLER,
    JOB_MANAGED_BY_LABEL,
    JOB_STEP_ID_LABEL,
    JOB_STEP_NAME_LABEL,
    JOB_TASK_ID_LABEL,
    JOB_TYPE_JOB,
    JOB_TYPE_LABEL,
    JOB_TYPE_STORAGE_CLEANUP,
    JOB_USES_PERSISTENT_STORAGE_LABEL,
    JOB_WORKSPACE_ID_LABEL,
    RESUMED_AT,
)
from nhx.core.jobs.app.providers import (
    ComputeResources,
    ComputeResourceSpec,
    ContainerSpec,
    CPUExecutionProvider,
    GPUExecutionProvider,
)
from nhx.core.jobs.app.schemas import (
    HelixJobEnvironmentVariable,
    HelixJobSecretEnvironmentVariableRef,
    HelixJobStepSpec,
    StepLifecycle,
)
from nhx.core.jobs.controllers.backends.base import (
    NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR,
    WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR,
    WORKLOAD_IDENTITY_TOKEN_FILE_PATH,
    WORKLOAD_IDENTITY_VOLUME_PATH,
    JobUpdate,
)
from nhx.core.jobs.controllers.backends.docker import (
    DEFAULT_VOLUME_PERMISSIONS_IMAGE,
    DOCKER_CONTAINER_START_WORKERS,
    DOCKER_RESUMED_AT_LABEL,
    DOCKER_WORKLOAD_DELEGATION_ID_LABEL,
    DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL,
    DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL,
    CPUDockerJobBackend,
    DockerJobExecutionProfileConfig,
    DockerJobStorageConfig,
    DockerVolumeMount,
    GPUDockerJobBackend,
)
from nhx.core.jobs.controllers.backends.exceptions import (
    FailedToScheduleError,
    JobStorageError,
    ResourceAllocationError,
    SchedulingDeferred,
)
from nhx.core.jobs.controllers.backends.workload_tokens import WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS
from nhx.core.jobs.entities import STEP_SPEC_NAME_CONFIG_KEY
from pydantic import ValidationError
from requests.exceptions import ChunkedEncodingError

from services.core.jobs.tests.controllers.client_mocks import data_response

TEST_JOBS_CONTROLLER_INSTANCE_ID = "test-owner"


@pytest.fixture(autouse=True)
def docker_owner_id(monkeypatch):
    monkeypatch.setenv("NHX_JOBS_DOCKER_OWNER_ID", TEST_JOBS_CONTROLLER_INSTANCE_ID)


def owned_container_labels(labels: dict) -> dict:
    return {
        **labels,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }


def step_identity_labels(step: HelixJobStepWithContext) -> dict:
    return {
        JOB_WORKSPACE_ID_LABEL: step.workspace,
        JOB_ID_LABEL: step.job,
        JOB_ATTEMPT_ID_LABEL: step.attempt_id,
        JOB_STEP_ID_LABEL: step.id,
    }


def assert_created_task_volumes_cleaned_up(docker_client_mock) -> None:
    created_volume_names = [volume_call.args[0] for volume_call in docker_client_mock.volumes.create.call_args_list]
    assert len(created_volume_names) == 3
    assert any(name.startswith("task-storage-") for name in created_volume_names)
    assert any(name.startswith("task-config-") for name in created_volume_names)
    assert any(name.startswith("task-workload-identity-") for name in created_volume_names)

    cleaned_volume_names = [volume_call.args[0] for volume_call in docker_client_mock.volumes.get.call_args_list]
    assert sorted(cleaned_volume_names) == sorted(created_volume_names)
    assert docker_client_mock.volumes.get.return_value.remove.call_count == 3


def workload_token_exchange_auth_config(enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        oidc=SimpleNamespace(
            workload=(SimpleNamespace(client_id="nemo-helix-workload", audience="nemo-helix") if enabled else None),
            audience=None,
        )
    )


def workload_delegation_store_mock() -> MagicMock:
    store = MagicMock()

    def save(entity: WorkloadDelegationEntity, *, require_opaque_subject_token_hash: bool) -> WorkloadDelegationEntity:
        saved = entity.model_copy()
        saved._id = "workload-delegation-test"
        return saved

    store.register = MagicMock(side_effect=save)
    store.revoke_by_id = MagicMock()
    return store


def _tar_of(name: str, data: bytes) -> bytes:
    """A tar archive of one file, as ``Container.get_archive`` streams it."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return archive.getvalue()


@pytest.fixture
def docker_client_mock(monkeypatch):
    """Mock docker client for testing."""

    # Needed so we can look up the current container's docker network.
    monkeypatch.setenv("HOSTNAME", "docker123")
    mock_container = MagicMock()
    mock_container.attrs = {"NetworkSettings": {"Networks": {"mock_network": "network_settings"}}}

    with (
        patch(
            "nhx.core.jobs.controllers.backends.docker.probe_docker",
            return_value=ProbeResult(available=True),
        ),
        patch("nhx.core.jobs.controllers.backends.docker.docker_from_env") as mock_docker_client,
    ):
        client = MagicMock()
        mock_docker_client.return_value = client

        # Set up containers.get behavior: return current container for hostname lookup,
        # but raise NotFound for job containers (so they get created in schedule tests)
        # However, allow tests to override this behavior by setting return_value
        def get_container_side_effect(name):
            if name == "docker123":  # hostname lookup
                return mock_container
            else:  # job containers
                raise NotFound("Container not found")

        client.containers.get.side_effect = get_container_side_effect
        client.containers.get._original_side_effect = get_container_side_effect

        mock_volume = MagicMock()
        client.volumes.get.return_value = mock_volume
        client.volumes.create.return_value = mock_volume

        # Patch containers.create to return a mock with .wait() returning success by default
        def create_container_mock(*args, **kwargs):
            container = MagicMock()
            container.id = kwargs.get("name", "mock-container-id")
            container.labels = kwargs.get("labels", {})
            # By default, .wait() returns success
            container.wait.return_value = {"StatusCode": 0}
            container.put_archive.return_value = None
            container.start.return_value = None
            container.remove.return_value = None
            # Every image has the jobs-launcher where the platform API image ships it.
            container.get_archive.return_value = ([_tar_of("jobs-launcher", b"launcher")], {})
            return container

        client.containers.create.side_effect = create_container_mock

        yield client


@pytest.fixture
def docker_job(mock_nemo_client, docker_client_mock, mock_platform_config) -> Iterator[CPUDockerJobBackend]:
    """Create a DockerJobBackend instance with mocked docker client."""
    with patch("nhx.core.jobs.controllers.backends.docker.get_platform_config", return_value=mock_platform_config):
        docker_job = CPUDockerJobBackend(
            mock_nemo_client,
            DockerJobExecutionProfileConfig(storage=DockerJobStorageConfig(volume_name="test_jobs_storage")),
            profile_name="default",
        )
        docker_job._client = docker_client_mock
        yield docker_job


@pytest.fixture
def test_job_step():
    """Create a test job step for testing."""
    return HelixJobStepWithContext(
        id="test-step-id",
        job="job-test-job-id",
        job_id="platform-job-test-uid",
        attempt_id="test-job-attempt-id",
        fileset="test-logs-fileset",
        workspace="default",
        name="test-step",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="test-image"),
                resources=ComputeResources(
                    limits=ComputeResourceSpec(
                        cpu="5",
                        memory="2Gi",
                    )
                ),
            ),
            config={"test_param": "value"},
            environment=[
                HelixJobEnvironmentVariable(name="ENV_VAR", value="test_value"),
                HelixJobEnvironmentVariable(name=EPHEMERAL_TASK_STORAGE_PATH_ENVVAR, value="/var/tmp"),
            ],
        ),
        status=HelixJobStatus.PENDING,
    )


@pytest.fixture
def test_job_step_with_persistence():
    """Create a test job step for testing."""
    return HelixJobStepWithContext(
        id="test-step-id",
        job="job-test-job-id",
        attempt_id="test-job-attempt-id",
        fileset="test-logs-fileset",
        name="test-step",
        workspace="default",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="test-image"),
                resources=ComputeResources(
                    limits=ComputeResourceSpec(
                        cpu="5",
                        memory="2Gi",
                    )
                ),
            ),
            config={"test_param": "value"},
            environment=[
                HelixJobEnvironmentVariable(name="ENV_VAR", value="test_value"),
                HelixJobEnvironmentVariable(name=PERSISTENT_JOB_STORAGE_PATH_ENVVAR, value="/var/test"),
                HelixJobEnvironmentVariable(name=EPHEMERAL_TASK_STORAGE_PATH_ENVVAR, value="/var/tmp"),
            ],
        ),
        status=HelixJobStatus.PENDING,
    )


def test_docker_job_schedule(docker_job, docker_client_mock, test_job_step):
    """Test that the schedule method calls docker client correctly."""
    # Setup
    step_spec = test_job_step.step_spec
    executor_config = step_spec.executor

    # Track created containers
    created_containers = []
    original_create_side_effect = docker_client_mock.containers.create.side_effect

    def track_create(*args, **kwargs):
        container = original_create_side_effect(*args, **kwargs)
        created_containers.append(container)
        return container

    docker_client_mock.containers.create.side_effect = track_create

    # Execute
    placement = docker_job.schedule(executor_config, test_job_step)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    assert (
        placement.placement_task_id
        == docker_client_mock.containers.create.call_args.kwargs["labels"][JOB_TASK_ID_LABEL]
    )
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Assert - should call containers.create twice: once for job-init container, once for job container
    assert docker_client_mock.containers.run.call_count == 0
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Get the job container call arguments (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    kwargs = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    # Verify container configuration
    assert kwargs["name"] == "job-test-job-id-test-step"
    assert kwargs["image"] == "test-image"
    assert kwargs["detach"] is True

    # Verify execution profile labels on job container
    assert "labels" in kwargs
    assert kwargs["labels"][JOB_CONTROLLER_INSTANCE_ID_LABEL] == TEST_JOBS_CONTROLLER_INSTANCE_ID
    assert kwargs["labels"][JOB_EXECUTION_BACKEND_LABEL] == "docker"
    assert kwargs["labels"][JOB_EXECUTION_PROFILE_LABEL] == "default"

    # Verify environment variables
    env = kwargs["environment"]
    assert NEMO_JOB_ID_ENVVAR in env
    assert NEMO_JOB_WORKSPACE_ENVVAR in env
    assert NEMO_JOB_FILESET_ENVVAR in env
    assert env[NEMO_JOB_FILESET_ENVVAR] == "test-logs-fileset"
    assert env["NEMO_JOB_UID"] == "platform-job-test-uid"
    assert "ENV_VAR" in env
    assert env["ENV_VAR"] == "test_value"
    assert PERSISTENT_JOB_STORAGE_PATH_ENVVAR not in env
    assert env[EPHEMERAL_TASK_STORAGE_PATH_ENVVAR] == "/var/tmp"

    # Assert that config warnings are disabled
    assert env["NHX_CONFIG_WARNINGS_DISABLED"] == "1"

    # Verify resource constraints
    assert kwargs["mem_limit"] == "2g"
    assert kwargs["nano_cpus"] == 5_000_000_000
    assert "cpu_count" not in kwargs

    # Verify mounts are used instead of volumes
    assert "mounts" in kwargs

    # Verify container.start was called on both containers (init container and job container)
    # job-init, the container the jobs-launcher is copied from (never started, then removed), and the job
    assert len(created_containers) == 3
    created_containers[0].start.assert_called_once()  # job-init container
    created_containers[1].start.assert_not_called()
    created_containers[1].remove.assert_called_once_with(force=True)
    created_containers[2].start.assert_called_once()  # job container


@pytest.mark.parametrize("console_export", [False, True], ids=["inherit", "console"])
def test_docker_job_schedule_passes_effective_otlp_log_settings(
    docker_job, docker_client_mock, test_job_step, monkeypatch, console_export: bool
):
    if console_export:
        docker_job._execution_profile_config.env[NHX_JOB_LOG_SOURCE_ENVVAR] = "console"
    monkeypatch.setattr(otel_settings, "otel_logs_exporter", "otlp")
    monkeypatch.setattr(otel_settings, "otel_sdk_disabled", False)
    monkeypatch.setattr(otel_settings, "otel_python_log_auto_instrumentation", True)
    monkeypatch.setattr(otel_settings, "otel_exporter_otlp_endpoint", "collector.example:4317")
    monkeypatch.setattr(otel_settings, "otel_exporter_otlp_protocol", "grpc")
    monkeypatch.setattr(otel_settings, "otel_exporter_otlp_logs_endpoint", None)
    monkeypatch.setattr(otel_settings, "otel_exporter_otlp_logs_protocol", None)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_INSECURE", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "collector.example:4317")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=controller-only")

    placement = docker_job.schedule(test_job_step.step_spec.executor, test_job_step)
    docker_job._container_run_threadpool.shutdown(wait=True)

    assert placement.status == HelixJobStatus.PENDING
    env = docker_client_mock.containers.create.call_args.kwargs["environment"]
    assert env[NHX_JOB_LOG_SOURCE_ENVVAR] == ""
    application_defaults = env[NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR]
    if console_export:
        assert application_defaults == ""
        assert env["OTEL_LOGS_EXPORTER"] == "none"
        assert env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR] == "collector.example:4317"
        assert env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL_ENVVAR] == "grpc"
        assert env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE_ENVVAR] == "true"
        assert env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR] == ""
    else:
        assert all(env[name] == "" for name in JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS)
        assert "OTEL_LOGS_EXPORTER" not in env
        assert json.loads(application_defaults) == {
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "collector.example:4317",
            "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc",
            "OTEL_EXPORTER_OTLP_LOGS_INSECURE": "true",
        }
    assert not set(env) & {
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
        "OTEL_EXPORTER_OTLP_LOGS_INSECURE",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
    }
    assert env[NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR].endswith(
        "/apis/files/v2/workspaces/default/filesets/test-logs-fileset/otlp/v1/logs"
    )


def test_docker_job_with_persistence_schedule(docker_job, docker_client_mock, test_job_step_with_persistence):
    """Test that the schedule method calls docker client correctly."""
    # Setup
    step_spec = test_job_step_with_persistence.step_spec
    executor_config = step_spec.executor

    # Track created containers
    created_containers = []
    original_create_side_effect = docker_client_mock.containers.create.side_effect

    def track_create(*args, **kwargs):
        container = original_create_side_effect(*args, **kwargs)
        created_containers.append(container)
        return container

    docker_client_mock.containers.create.side_effect = track_create

    # Execute
    docker_job.schedule(executor_config, test_job_step_with_persistence)
    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Assert - should call containers.create twice: once for job-init container, once for job container
    assert docker_client_mock.containers.run.call_count == 0
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Get the job container call arguments (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    kwargs = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    # Verify container configuration
    assert kwargs["name"] == "job-test-job-id-test-step"
    assert kwargs["image"] == "test-image"
    assert kwargs["detach"] is True

    # Verify execution profile labels on job container
    assert "labels" in kwargs
    assert kwargs["labels"][JOB_CONTROLLER_INSTANCE_ID_LABEL] == TEST_JOBS_CONTROLLER_INSTANCE_ID
    assert kwargs["labels"][JOB_EXECUTION_BACKEND_LABEL] == "docker"
    assert kwargs["labels"][JOB_EXECUTION_PROFILE_LABEL] == "default"

    # Verify environment variables
    env = kwargs["environment"]
    assert NEMO_JOB_ID_ENVVAR in env
    assert NEMO_JOB_WORKSPACE_ENVVAR in env
    assert NEMO_JOB_FILESET_ENVVAR in env
    assert env[NEMO_JOB_FILESET_ENVVAR] == "test-logs-fileset"
    assert "ENV_VAR" in env
    assert env["ENV_VAR"] == "test_value"
    assert env[PERSISTENT_JOB_STORAGE_PATH_ENVVAR] == "/var/test"
    assert env[EPHEMERAL_TASK_STORAGE_PATH_ENVVAR] == "/var/tmp"

    # Assert that config warnings are disabled
    assert env["NHX_CONFIG_WARNINGS_DISABLED"] == "1"

    # Verify resource constraints
    assert kwargs["mem_limit"] == "2g"
    assert kwargs["nano_cpus"] == 5_000_000_000
    assert "cpu_count" not in kwargs

    # Verify mounts are used instead of volumes
    assert "mounts" in kwargs

    # Verify container.start was called on both containers (init container and job container)
    # job-init, the container the jobs-launcher is copied from (never started, then removed), and the job
    assert len(created_containers) == 3
    created_containers[0].start.assert_called_once()  # job-init container
    created_containers[1].start.assert_not_called()
    created_containers[1].remove.assert_called_once_with(force=True)
    created_containers[2].start.assert_called_once()  # job container


def test_docker_job_sync(docker_job, docker_client_mock, mock_jobs_client, test_job_step):
    """Test that the sync method correctly interprets container status."""
    # Setup container mock with "running" status
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.status = "running"
    container_mock.attrs = {"State": {"ExitCode": 0}}
    task_id = uuid.uuid4().hex
    container_mock.labels = {
        JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
        JOB_ID_LABEL: test_job_step.job,
        JOB_STEP_NAME_LABEL: test_job_step.name,
        JOB_TASK_ID_LABEL: task_id,
    }
    # Error-path status derivation reads container.logs(...).decode() for error_stack.
    container_mock.logs.return_value = b"boom"
    # Clear side_effect so return_value takes precedence
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    # Test sync with running container
    update = docker_job.sync(test_job_step)
    assert update.status == "active"
    docker_client_mock.containers.get.assert_called_with("job-test-job-id-test-step")
    container_mock.remove.assert_not_called()
    # Volume should not be removed for running container
    docker_client_mock.volumes.get.return_value.remove.assert_not_called()

    # Reset call count
    docker_client_mock.containers.get.reset_mock()

    # Test sync with exited container (success)
    container_mock.status = "exited"
    update = docker_job.sync(test_job_step)
    assert update.status == "completed"
    # Container removed as part of cleanup_steps
    container_mock.remove.assert_not_called()

    # Reset for next test
    container_mock.remove.reset_mock()
    docker_client_mock.volumes.get.reset_mock()
    docker_client_mock.volumes.get.return_value.remove.reset_mock()

    # Test sync with exited container (failure)
    docker_client_mock.containers.get.reset_mock()
    container_mock.attrs = {"State": {"ExitCode": 1}}
    update = docker_job.sync(test_job_step)
    assert update.status == "error"
    container_mock.remove.assert_not_called()
    docker_client_mock.volumes.get.assert_not_called()

    # Test sync with container not found
    docker_client_mock.containers.get.side_effect = NotFound("Container not found")
    update = docker_job.sync(test_job_step)
    assert update.status == "pending"

    # Test sync with container not found and job not in pending state
    test_job_step.status = HelixJobStatus.ACTIVE
    mock_jobs_client.list_job_step_tasks.return_value = data_response(SimpleNamespace(data=[]))
    update = docker_job.sync(test_job_step)
    assert update.status == "error"


def test_docker_job_sync_active_missing_container_uses_terminal_task_fallback(
    docker_job, docker_client_mock, mock_jobs_client, test_job_step
):
    """A removed Docker container should not fail a step whose task already finished."""
    test_job_step.status = HelixJobStatus.ACTIVE
    now = datetime.datetime.now(datetime.timezone.utc)
    mock_jobs_client.list_job_step_tasks.return_value = data_response(
        SimpleNamespace(
            data=[
                SimpleNamespace(
                    status=HelixJobStatus.ACTIVE,
                    status_details={"message": "Job is running"},
                    error_details={},
                    created_at=now - datetime.timedelta(seconds=2),
                    updated_at=now - datetime.timedelta(seconds=2),
                ),
                SimpleNamespace(
                    status=HelixJobStatus.COMPLETED,
                    status_details={"message": "Download complete"},
                    error_details={},
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
    )
    docker_client_mock.containers.get.side_effect = NotFound("Container not found")

    update = docker_job.sync(test_job_step)

    assert update.status == HelixJobStatus.COMPLETED
    assert update.status_details == {"message": "Download complete"}
    assert update.error_details == {}
    mock_jobs_client.update_attempt_step_task.assert_not_called()


def test_docker_job_sync_active_missing_container_prefers_terminal_task_over_ttl(
    docker_job, docker_client_mock, mock_jobs_client, test_job_step
):
    """Terminal task state wins even when active-step TTL is exceeded."""
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_active
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 60)
    test_job_step.status = HelixJobStatus.ACTIVE
    test_job_step.created_at = old_timestamp
    test_job_step.updated_at = old_timestamp
    mock_jobs_client.list_job_step_tasks.return_value = data_response(
        SimpleNamespace(
            data=[
                SimpleNamespace(
                    status=HelixJobStatus.COMPLETED,
                    status_details={"message": "Download complete"},
                    error_details={},
                    created_at=old_timestamp,
                    updated_at=old_timestamp,
                )
            ]
        )
    )
    docker_client_mock.containers.get.side_effect = NotFound("Container not found")

    update = docker_job.sync(test_job_step)

    assert update.status == HelixJobStatus.COMPLETED
    assert update.error_details == {}
    mock_jobs_client.update_attempt_step_task.assert_not_called()


def test_docker_job_sync_pausing_sigterm(docker_job, docker_client_mock, test_job_step):
    """A clean exit while pausing becomes paused without stopping the container again."""

    test_job_step.status = HelixJobStatus.PAUSING
    test_job_step.status_details = {
        "pause_requested_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    test_job_step.step_spec.lifecycle = StepLifecycle(pause_deadline_seconds=3600)
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": 75}}
    task_id = uuid.uuid4().hex
    container_mock.labels = owned_container_labels(
        {
            JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
            JOB_ID_LABEL: test_job_step.job,
            JOB_STEP_NAME_LABEL: test_job_step.name,
            JOB_TASK_ID_LABEL: task_id,
        }
    )
    # Clear side_effect so return_value takes precedence
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    # Test sync with running container
    update = docker_job.sync(test_job_step)
    assert update.status == "paused"
    docker_client_mock.containers.get.assert_called_with("job-test-job-id-test-step")
    container_mock.remove.assert_not_called()
    container_mock.stop.assert_not_called()
    container_mock.kill.assert_not_called()


def _docker_pausing_step(step, *, requested_ago_seconds: int = 0, deadline_seconds: int = 3600):
    step.status = HelixJobStatus.PAUSING
    requested_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=requested_ago_seconds)
    step.status_details = {"pause_requested_at": requested_at.isoformat()}
    step.step_spec.lifecycle = StepLifecycle(pause_deadline_seconds=deadline_seconds)
    return step


@pytest.mark.parametrize("exit_code,expected", [(0, HelixJobStatus.COMPLETED), (1, HelixJobStatus.ERROR)])
def test_docker_job_sync_pausing_exit_code(docker_job, docker_client_mock, test_job_step, exit_code, expected):
    """Exit 0 while pausing means training finished. Any code other than 0 or 75 is an error."""
    step = _docker_pausing_step(test_job_step)
    container_mock = MagicMock()
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": exit_code}}
    container_mock.logs.return_value = b""
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    update = docker_job.sync(step)

    assert update.status == expected
    container_mock.kill.assert_not_called()


@pytest.mark.parametrize(
    "exit_code,expected",
    [(75, HelixJobStatus.PAUSED), (0, HelixJobStatus.COMPLETED), (1, HelixJobStatus.ERROR)],
)
def test_docker_job_sync_pausing_exit_updates_the_task(
    docker_job, docker_client_mock, mock_jobs_client, test_job_step, exit_code, expected
):
    """The exited container's task gets the step's outcome, with the log tail when it failed."""
    step = _docker_pausing_step(test_job_step)
    container_mock = MagicMock()
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": exit_code}}
    container_mock.labels = owned_container_labels({JOB_TASK_ID_LABEL: "task-1"})
    container_mock.logs.return_value = b"Traceback: out of memory"
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    update = docker_job.sync(step)

    task_update = mock_jobs_client.update_attempt_step_task.call_args.kwargs
    assert task_update["name"] == "task-1"
    assert task_update["body"].status == expected
    assert task_update["body"].status_details == update.status_details
    assert task_update["body"].error_details == (update.error_details or {})
    expected_stack = "Traceback: out of memory" if expected == HelixJobStatus.ERROR else ""
    assert task_update["body"].error_stack == expected_stack


def test_docker_job_sync_pausing_deadline_kills_container(
    docker_job, docker_client_mock, mock_jobs_client, test_job_step
):
    """The deadline kills an owned container and fails its task as well as the step."""
    step = _docker_pausing_step(test_job_step, requested_ago_seconds=120, deadline_seconds=60)
    container_mock = MagicMock()
    container_mock.status = "running"
    container_mock.labels = owned_container_labels({JOB_TASK_ID_LABEL: "task-1"})
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    update = docker_job.sync(step)

    assert update.status == HelixJobStatus.ERROR
    container_mock.kill.assert_called_once()
    task_update = mock_jobs_client.update_attempt_step_task.call_args.kwargs
    assert task_update["name"] == "task-1"
    assert task_update["body"].status == HelixJobStatus.ERROR


def test_docker_job_sync_pausing_without_a_container_is_paused(docker_job, docker_client_mock, test_job_step):
    """A step paused before its container exists has nothing to wait for."""
    step = _docker_pausing_step(test_job_step)
    docker_client_mock.containers.get.side_effect = NotFound("Container not found")

    update = docker_job.sync(step)

    assert update.status == HelixJobStatus.PAUSED


def test_docker_job_sync_pausing_without_a_container_is_paused_after_the_deadline(
    docker_job, docker_client_mock, test_job_step
):
    """A missing container has nothing left to stop, so the deadline does not turn it into an error."""
    step = _docker_pausing_step(test_job_step, requested_ago_seconds=120, deadline_seconds=60)
    docker_client_mock.containers.get.side_effect = NotFound("Container not found")

    assert docker_job.sync(step).status == HelixJobStatus.PAUSED


@pytest.mark.parametrize(
    "exited_after_request_seconds,expected",
    [(30, HelixJobStatus.PAUSED), (90, HelixJobStatus.ERROR)],
)
def test_docker_job_sync_pausing_judges_an_exit_seen_late_by_its_exit_time(
    docker_job, docker_client_mock, test_job_step, exited_after_request_seconds, expected
):
    """Exit 75 seen after the deadline still pauses when the container exited before it."""
    step = _docker_pausing_step(test_job_step, requested_ago_seconds=120, deadline_seconds=60)
    requested_at = datetime.datetime.fromisoformat(step.status_details["pause_requested_at"])
    exited_at = requested_at + datetime.timedelta(seconds=exited_after_request_seconds)
    container_mock = MagicMock()
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": 75, "FinishedAt": exited_at.isoformat()}}
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    update = docker_job.sync(step)

    assert update.status == expected
    container_mock.kill.assert_not_called()


def test_docker_job_sync_pausing_leaves_running_container(docker_job, docker_client_mock, test_job_step):
    test_job_step.status = HelixJobStatus.PAUSING
    test_job_step.status_details = {
        "pause_requested_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    test_job_step.step_spec.lifecycle = StepLifecycle(pause_deadline_seconds=3600)
    container_mock = MagicMock()
    container_mock.status = "running"
    container_mock.attrs = {"State": {"ExitCode": 0}, "Image": "sha256:running"}
    # Reading the image through the container would look it up again and fail once it is pruned.
    type(container_mock).image = PropertyMock(side_effect=AssertionError("image lookup"))
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    update = docker_job.sync(test_job_step)

    assert update.status == HelixJobStatus.PAUSING
    assert update.status_details["image_digest"] == "sha256:running"
    container_mock.stop.assert_not_called()
    container_mock.kill.assert_not_called()


def _stopped_container(docker_client_mock, *, owned: bool) -> MagicMock:
    stopped = MagicMock()
    stopped.status = "exited"
    stopped.name = "job-test-job-id-test-step"
    labels = {JOB_WORKSPACE_ID_LABEL: "default", JOB_ID_LABEL: "job-test-job-id", JOB_TASK_ID_LABEL: "old-task"}
    stopped.labels = owned_container_labels(labels) if owned else labels
    stopped.remove.side_effect = lambda **_: setattr(stopped, "status", "removed")
    original = docker_client_mock.containers.get.side_effect

    def get_container(name):
        if name == "docker123":
            return original(name)
        if stopped.status == "removed":
            raise NotFound("Container not found")
        return stopped

    docker_client_mock.containers.get.side_effect = get_container
    return stopped


def test_docker_schedule_removes_stopped_container_before_creating(docker_job, docker_client_mock, test_job_step):
    """The stopped container and its task volumes are removed before the same-name container is created."""
    stopped = _stopped_container(docker_client_mock, owned=True)

    docker_job.schedule(test_job_step.step_spec.executor, test_job_step)
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()

    stopped.remove.assert_called_once_with(force=True)
    removed_volumes = [volume_call.args[0] for volume_call in docker_client_mock.volumes.get.call_args_list]
    assert "task-storage-default-job-test-job-id-old-task" in removed_volumes
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3


def test_docker_schedule_defers_when_the_stopped_container_cannot_be_removed(
    docker_job, docker_client_mock, test_job_step
):
    """A failed removal is retried on a later tick instead of failing the create with a name conflict."""
    stopped = _stopped_container(docker_client_mock, owned=True)
    stopped.remove.side_effect = APIError("removal failed")

    with pytest.raises(SchedulingDeferred):
        docker_job.schedule(test_job_step.step_spec.executor, test_job_step)

    docker_client_mock.containers.create.assert_not_called()


def test_docker_schedule_does_not_remove_another_controllers_container(docker_job, docker_client_mock, test_job_step):
    """A same-name container from another jobs controller is left alone and the step cannot start."""
    stopped = _stopped_container(docker_client_mock, owned=False)

    with pytest.raises(FailedToScheduleError, match="another jobs controller"):
        docker_job.schedule(test_job_step.step_spec.executor, test_job_step)

    stopped.remove.assert_not_called()
    docker_client_mock.containers.create.assert_not_called()


@pytest.mark.parametrize("label", [JOB_WORKSPACE_ID_LABEL, JOB_ATTEMPT_ID_LABEL, JOB_STEP_ID_LABEL])
def test_same_name_is_not_step_identity(docker_job, test_job_step, label):
    container = MagicMock(status="running", labels=owned_container_labels(step_identity_labels(test_job_step)))
    container.labels[label] = "other-id"
    with patch.object(docker_job, "get_container", return_value=container):
        cancelling = test_job_step.model_copy(update={"status": HelixJobStatus.CANCELLING})
        assert docker_job.sync(cancelling).status == HelixJobStatus.CANCELLED
        with pytest.raises(FailedToScheduleError if label == JOB_WORKSPACE_ID_LABEL else SchedulingDeferred):
            docker_job._remove_stopped_container_before_scheduling(test_job_step)
        # A collision can also appear after preflight, before the background start worker runs.
        with (
            patch.object(docker_job, "cancel_scheduling", return_value=False),
            pytest.raises(FailedToScheduleError, match="Refusing to adopt"),
        ):
            docker_job._run_container_in_thread(test_job_step, {})
        assert docker_job._remove_container_after_failed_schedule(test_job_step, reason="scheduling_error")
    container.start.assert_not_called()
    container.stop.assert_not_called()
    container.remove.assert_not_called()


def test_docker_job_sync_cancelling_sigterm(docker_job, docker_client_mock, test_job_step):
    """Test that the cancel method stops the container."""

    test_job_step.status = HelixJobStatus.CANCELLING
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": 0}}  # SIGTERM will set exit code 0 if exited gracefully
    task_id = uuid.uuid4().hex
    container_mock.labels = owned_container_labels(
        {
            JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
            JOB_ID_LABEL: test_job_step.job,
            JOB_STEP_NAME_LABEL: test_job_step.name,
            JOB_TASK_ID_LABEL: task_id,
        }
    )
    container_mock.labels.update(step_identity_labels(test_job_step))
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    update = docker_job.sync(test_job_step)
    assert update.status == "cancelled"
    container_mock.stop.assert_called_once()
    docker_client_mock.containers.get.assert_called_with("job-test-job-id-test-step")
    # Container removed as part of cleanup_steps
    container_mock.remove.assert_not_called()


@pytest.mark.parametrize("exit_code", [1, 137, 143, 255])
def test_docker_job_sync_cancelling_nonzero_exit(
    docker_job, docker_client_mock, mock_jobs_client, test_job_step, exit_code
):
    """Cancellation intent wins over entrypoint-specific post-stop exit codes."""

    test_job_step.status = HelixJobStatus.CANCELLING
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": exit_code}}
    task_id = uuid.uuid4().hex
    container_mock.labels = owned_container_labels(
        {
            JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
            JOB_ID_LABEL: test_job_step.job,
            JOB_STEP_NAME_LABEL: test_job_step.name,
            JOB_TASK_ID_LABEL: task_id,
        }
    )
    # Clear side_effect so return_value takes precedence
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    container_mock.labels.update(step_identity_labels(test_job_step))
    update = docker_job.sync(test_job_step)
    assert update.status == "cancelled"
    assert update.status_details == {"message": f"Job was cancelled successfully with exit code {exit_code}"}
    assert update.error_details == {}
    docker_client_mock.containers.get.assert_called_with("job-test-job-id-test-step")
    task_update = mock_jobs_client.update_attempt_step_task.call_args.kwargs["body"]
    assert task_update.status == HelixJobStatus.CANCELLED
    assert task_update.error_stack == ""
    # Container removed as part of cleanup_steps
    container_mock.remove.assert_not_called()


def test_docker_job_schedule_no_resources(docker_job, docker_client_mock):
    """Test that scheduling works with providers that don't have resources attribute."""
    # Create a provider without resources attribute
    provider = CPUExecutionProvider(container=ContainerSpec(image="test-image:latest"))

    test_job_step = HelixJobStepWithContext(
        id="test-step-id",
        job="job-test-job-id",
        attempt_id="test-job-attempt-id",
        workspace="default",
        fileset="test-logs-fileset",
        name="test-step",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="test-image"),
            ),
            config={"test_param": "value"},
            environment=[HelixJobEnvironmentVariable(name="ENV_VAR", value="test_value")],
        ),
        status=HelixJobStatus.PENDING,
    )

    # Should not raise an AttributeError
    docker_job.schedule(provider, test_job_step)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify that containers were created (init + job)
    assert docker_client_mock.containers.run.call_count == 0
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Get the job container call arguments (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    container_args = (
        create_call_args[1] if create_call_args[1] else create_call_args[0][0] if create_call_args[0] else {}
    )

    assert "network" in container_args

    # Should not have mem_limit or a CPU limit since no resources were specified
    assert "mem_limit" not in container_args
    assert "nano_cpus" not in container_args
    assert "cpu_count" not in container_args


@pytest.mark.parametrize(
    ("cpu", "expected_nano_cpus"),
    [
        ("4", 4_000_000_000),
        ("2.5", 2_500_000_000),
        ("500m", 500_000_000),
        ("16", 8_000_000_000),  # capped at the daemon's CPU count, which Docker enforces
    ],
)
@pytest.mark.parametrize("backend_type", [CPUDockerJobBackend, GPUDockerJobBackend])
def test_apply_resource_limits_sets_docker_cpu_quota(backend_type, docker_client_mock, cpu, expected_nano_cpus):
    """A Kubernetes CPU limit becomes Docker's CPU quota; cpu_count is Windows-only and ignored on Linux."""
    docker_client_mock.info.return_value = {"NCPU": 8}
    backend = object.__new__(backend_type)
    backend._client = docker_client_mock
    resources = ComputeResources(limits=ComputeResourceSpec(cpu=cpu))

    container_args = backend.apply_resource_limits({}, resources)

    assert container_args["nano_cpus"] == expected_nano_cpus
    assert "cpu_count" not in container_args


def test_apply_resource_limits_skips_cpu_quota_without_cfs_support(docker_job, docker_client_mock, caplog):
    """Docker rejects nano_cpus when the daemon has no CFS quota support (e.g. rootless without the cpu controller)."""
    docker_client_mock.info.return_value = {"NCPU": 8, "CpuCfsQuota": False}
    resources = ComputeResources(limits=ComputeResourceSpec(cpu="4", memory="2Gi"))

    container_args = docker_job.apply_resource_limits({}, resources)

    assert container_args == {"mem_limit": "2g"}
    assert "does not support CPU CFS quota" in caplog.text


@pytest.mark.parametrize(
    "resources",
    [
        None,
        ComputeResources(),
        ComputeResources(limits=ComputeResourceSpec(memory="2Gi")),
        ComputeResources(limits=ComputeResourceSpec(cpu="0")),
    ],
)
def test_docker_cpu_limit_does_not_query_daemon_without_cpu_limit(docker_job, docker_client_mock, resources):
    args = docker_job.apply_resource_limits({}, resources)
    assert "nano_cpus" not in args
    assert "cpu_count" not in args
    docker_client_mock.info.assert_not_called()


@pytest.mark.parametrize("backend_type", [CPUDockerJobBackend, GPUDockerJobBackend])
@pytest.mark.parametrize("cpu", ["-1", "0.0000000001", "NaN", "Infinity", "invalid"])
def test_docker_cpu_limit_rejects_invalid_values(backend_type, docker_client_mock, cpu):
    backend = object.__new__(backend_type)
    backend._client = docker_client_mock
    resources = ComputeResources(limits=ComputeResourceSpec(cpu=cpu))

    with pytest.raises(ValueError):
        backend.apply_resource_limits({}, resources)

    docker_client_mock.info.assert_not_called()


@pytest.mark.parametrize("backend_type", [CPUDockerJobBackend, GPUDockerJobBackend])
@pytest.mark.parametrize("error", [DockerException("daemon unavailable"), APIError("info failed")])
def test_docker_cpu_limit_propagates_daemon_info_failure(backend_type, docker_client_mock, error):
    backend = object.__new__(backend_type)
    backend._client = docker_client_mock
    docker_client_mock.info.side_effect = error
    resources = ComputeResources(limits=ComputeResourceSpec(cpu="500m"))

    with pytest.raises(type(error), match=str(error)):
        backend.apply_resource_limits({}, resources)


def test_docker_job_schedule_with_secrets(docker_job, docker_client_mock):
    """Test that scheduling works when secrets are provided."""
    # Create a provider without resources attribute
    provider = CPUExecutionProvider(container=ContainerSpec(image="test-image:latest"))

    test_job_step = HelixJobStepWithContext(
        id="test-step-id",
        job="job-test-job-id",
        attempt_id="test-job-attempt-id",
        fileset="test-logs-fileset",
        workspace="default",
        name="test-step",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="test-image"),
            ),
            config={"test_param": "value"},
            environment=[
                HelixJobEnvironmentVariable(name="ENV_VAR", value="test_value"),
                HelixJobEnvironmentVariable(
                    name="SECRET_ENV_VAR",
                    from_secret=HelixJobSecretEnvironmentVariableRef(
                        name="test-secret",
                    ),
                ),
            ],
            secret_ids={"default/test-secret": "secret-test"},
        ),
        status=HelixJobStatus.PENDING,
    )

    # Should not raise an AttributeError
    docker_job.schedule(provider, test_job_step)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify that containers were created (init + job)
    assert docker_client_mock.containers.run.call_count == 0
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Get the job container call arguments (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    container_args = (
        create_call_args[1] if create_call_args[1] else create_call_args[0][0] if create_call_args[0] else {}
    )

    # Ensure environment variables include the secret content
    env_vars = container_args.get("environment", {})
    assert "NEMO_JOB_SECRETS" in env_vars
    assert env_vars["NEMO_JOB_SECRETS"] == "SECRET_ENV_VAR=default/test-secret#secret-test"


def test_docker_job_nemo_job_secrets_format_same_and_cross_workspace(docker_job, docker_client_mock):
    """NEMO_JOB_SECRETS is correctly formatted for same-workspace and cross-workspace secret refs.

    Jobs can reference secrets from other workspaces when the user has permissions.
    Format must be ENV_VAR=workspace/secret_name#secret_id per SECRETS.md; cross-workspace refs
    use the explicit workspace/secret_name from from_secret.name.
    """
    provider = CPUExecutionProvider(container=ContainerSpec(image="test-image:latest"))
    # Step in workspace "default"; one secret in same workspace, one in other workspace
    test_job_step = HelixJobStepWithContext(
        id="test-step-id",
        job="job-test-job-id",
        attempt_id="test-job-attempt-id",
        fileset="test-logs-fileset",
        workspace="default",
        name="test-step",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="test-image"),
            ),
            config={},
            environment=[
                HelixJobEnvironmentVariable(
                    name="LOCAL_SECRET",
                    from_secret=HelixJobSecretEnvironmentVariableRef(name="local-secret"),
                ),
                HelixJobEnvironmentVariable(
                    name="CROSS_WORKSPACE_SECRET",
                    from_secret=HelixJobSecretEnvironmentVariableRef(name="other-ws/shared-secret"),
                ),
            ],
            secret_ids={"default/local-secret": "secret-local", "other-ws/shared-secret": "secret-shared"},
        ),
        status=HelixJobStatus.PENDING,
    )

    docker_job.schedule(provider, test_job_step)
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()

    create_call_args = docker_client_mock.containers.create.call_args
    container_args = (
        create_call_args[1] if create_call_args[1] else create_call_args[0][0] if create_call_args[0] else {}
    )
    env_vars = container_args.get("environment", {})
    nemo_secrets = env_vars.get("NEMO_JOB_SECRETS", "")

    # Same-workspace ref (no "/" in name) uses step workspace: default/local-secret
    assert "LOCAL_SECRET=default/local-secret#secret-local" in nemo_secrets
    # Cross-workspace ref ("other-ws/shared-secret") is passed through as other-ws/shared-secret
    assert "CROSS_WORKSPACE_SECRET=other-ws/shared-secret#secret-shared" in nemo_secrets
    # Comma-separated, order may vary
    parts = [p.strip() for p in nemo_secrets.split(",")]
    assert len(parts) == 2
    assert set(parts) == {
        "LOCAL_SECRET=default/local-secret#secret-local",
        "CROSS_WORKSPACE_SECRET=other-ws/shared-secret#secret-shared",
    }


def test_docker_job_profile_environment_applied(mock_nemo_client, docker_client_mock, mock_platform_config):
    """Profile environment (e.g. HOME=/tmp) is applied to scheduled job containers."""
    provider = CPUExecutionProvider(container=ContainerSpec(image="test-image:latest"))
    config = DockerJobExecutionProfileConfig(
        storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
        env={"HOME": "/tmp"},
    )
    with patch("nhx.core.jobs.controllers.backends.docker.get_platform_config", return_value=mock_platform_config):
        backend = CPUDockerJobBackend(mock_nemo_client, config, profile_name="default")
        backend._client = docker_client_mock

    test_job_step = HelixJobStepWithContext(
        id="test-step-id",
        job="job-test-job-id",
        attempt_id="test-job-attempt-id",
        workspace="default",
        fileset="test-logs-fileset",
        name="test-step",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="test-image"),
            ),
            config={},
            environment=[HelixJobEnvironmentVariable(name="ENV_VAR", value="test_value")],
        ),
        status=HelixJobStatus.PENDING,
    )

    backend.schedule(provider, test_job_step)
    backend._container_run_threadpool.shutdown(wait=True)
    backend._container_run_threadpool = MagicMock()

    create_call_args = docker_client_mock.containers.create.call_args
    container_args = (
        create_call_args[1] if create_call_args[1] else create_call_args[0][0] if create_call_args[0] else {}
    )
    env_vars = container_args.get("environment", {})
    assert env_vars.get("HOME") == "/tmp"
    assert env_vars.get("ENV_VAR") == "test_value"


def test_docker_job_uses_service_discovery_urls_for_job_runtime(mock_nemo_client, docker_client_mock, test_job_step):
    """Job containers use routable service_discovery URLs instead of local in-process service URLs."""
    platform_config = HelixConfig(  # type: ignore[abstract]
        base_url="http://127.0.0.1:8080",
        services="jobs,files,models,secrets",
        service_discovery={
            "platform": "https://nemo-gateway:8080",
            "auth": "https://nemo-auth:8080",
        },
        loopback_address="nemo-gateway",
    )
    with patch("nhx.core.jobs.controllers.backends.docker.get_platform_config", return_value=platform_config):
        backend = CPUDockerJobBackend(
            mock_nemo_client,
            DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        backend._client = docker_client_mock

        backend.schedule(test_job_step.step_spec.executor, test_job_step)
        backend._container_run_threadpool.shutdown(wait=True)
        backend._container_run_threadpool = MagicMock()

    create_call_args = docker_client_mock.containers.create.call_args
    container_args = create_call_args[1] if create_call_args[1] else create_call_args[0][0]
    env_vars = container_args.get("environment", {})

    assert env_vars["NHX_BASE_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_AUTH_URL"] == "https://nemo-auth:8080"
    assert env_vars["NHX_JOBS_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_FILES_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_MODELS_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_SECRETS_URL"] == "https://nemo-gateway:8080"
    assert env_vars[NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR].startswith("https://nemo-gateway:8080/apis/files/")
    assert env_vars[NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR] == ""


def test_docker_job_execution_profile_config_rejects_reserved_env_vars():
    """DockerJobExecutionProfileConfig raises when environment contains reserved names."""
    with pytest.raises(ValidationError) as exc_info:
        DockerJobExecutionProfileConfig(
            storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            env={"NEMO_JOB_ID": "x"},
        )
    assert "NEMO_JOB_ID" in str(exc_info.value)
    assert "reserved" in str(exc_info.value).lower()


def test_docker_job_rejects_reserved_step_auth_env_vars(docker_job, test_job_step):
    test_job_step.step_spec.environment.append(
        HelixJobEnvironmentVariable(name=WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR, value="/tmp/token")
    )

    with pytest.raises(ValueError, match=WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR):
        docker_job.schedule(test_job_step.step_spec.executor, test_job_step)


@pytest.mark.parametrize(
    ("name", "from_secret", "match"),
    [
        ("NHX_PRINCIPAL", None, "NHX_PRINCIPAL"),
        ("NEMO_JOB_SECRETS", None, "NEMO_JOB_SECRETS"),
        ('NHX_PRINCIPAL={"id":"service:jobs","x":"', None, "must not contain"),
        ("X=default/a,NHX_PRINCIPAL", HelixJobSecretEnvironmentVariableRef(name="b"), "must match"),
    ],
)
def test_docker_job_rejects_platform_injected_and_malformed_step_env_names(
    docker_job, test_job_step, name, from_secret, match
):
    test_job_step.step_spec.environment.append(
        HelixJobEnvironmentVariable(name=name, value=None if from_secret else "attacker", from_secret=from_secret)
    )

    with pytest.raises(ValueError, match=match):
        docker_job.schedule(test_job_step.step_spec.executor, test_job_step)


def test_docker_job_injects_workload_identity_volume_when_token_exchange_enabled(
    docker_job, docker_client_mock, test_job_step_with_auth_context
):
    auth_config = workload_token_exchange_auth_config()
    expected_delegation_name = docker_delegation_name(
        workload_workspace=test_job_step_with_auth_context.workspace,
        job_id=test_job_step_with_auth_context.job,
        attempt_id=test_job_step_with_auth_context.attempt_id,
        step_id=test_job_step_with_auth_context.id,
    )
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    test_job_step_with_auth_context.step_spec.environment = [
        HelixJobEnvironmentVariable(name="KEY", from_secret=HelixJobSecretEnvironmentVariableRef(name="team/shared"))
    ]
    test_job_step_with_auth_context.step_spec.secret_refs = ["key"]
    test_job_step_with_auth_context.step_spec.secret_ids = {"team/shared": "secret-shared", "default/key": "secret-key"}
    test_job_step_with_auth_context.auth_context.service_attributes = {"secrets": {"readable": {"other/forged": None}}}

    with (
        patch("nhx.common.config.get_auth_config", return_value=auth_config),
        patch.object(
            docker_job,
            "_write_workload_identity_subject_token",
            wraps=docker_job._write_workload_identity_subject_token,
        ) as write_workload_token,
    ):
        docker_job.schedule(test_job_step_with_auth_context.step_spec.executor, test_job_step_with_auth_context)

    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()

    workload_delegation_store.register.assert_called_once()
    delegation = workload_delegation_store.register.call_args.args[0]
    assert delegation.name == expected_delegation_name
    assert delegation.workload_subject == expected_delegation_name
    assert delegation.workload_audience == "nemo-helix"
    assert delegation.workload_workspace == test_job_step_with_auth_context.workspace
    assert delegation.workload_kind == "job"
    assert delegation.workload_id == test_job_step_with_auth_context.job
    assert delegation.workload_generation == (
        f"{test_job_step_with_auth_context.attempt_id}/{test_job_step_with_auth_context.id}"
    )
    assert delegation.job_id == test_job_step_with_auth_context.job
    assert delegation.job_uid == test_job_step_with_auth_context.job_id  # the Job's immutable ID, as on Kubernetes
    assert delegation.auth_context.service_attributes == {
        "secrets": {"readable": {"default/key": "secret-key", "team/shared": "secret-shared"}}
    }
    assert delegation.attempt_id == test_job_step_with_auth_context.attempt_id
    assert delegation.step_id == test_job_step_with_auth_context.id
    assert delegation.auth_context.principal_id == "creator@example.com"
    assert delegation.opaque_subject_token_hash is not None
    write_workload_token.assert_called_once()
    written_subject_token = write_workload_token.call_args.args[1]
    parsed_subject_token = parse_opaque_docker_proof_token(written_subject_token)
    assert parsed_subject_token.delegation_name == expected_delegation_name
    assert verify_opaque_docker_proof_token_hash(
        parsed_subject_token.secret,
        delegation.opaque_subject_token_hash,
    )

    job_create_call = next(
        call
        for call in docker_client_mock.containers.create.call_args_list
        if call.kwargs.get("name") == "job-test-job-id-test-step"
    )
    kwargs = job_create_call.kwargs
    env = kwargs["environment"]
    assert env[WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR] == WORKLOAD_IDENTITY_TOKEN_FILE_PATH
    assert NHX_PRINCIPAL_ENVVAR not in env

    mounts = kwargs["mounts"]
    workload_identity_mount = next(m for m in mounts if m["Target"] == WORKLOAD_IDENTITY_VOLUME_PATH)
    assert workload_identity_mount["Type"] == "volume"
    assert workload_identity_mount["Source"].startswith(
        f"task-workload-identity-{test_job_step_with_auth_context.workspace}-{test_job_step_with_auth_context.job}-"
    )
    assert workload_identity_mount["ReadOnly"] is True
    assert kwargs["labels"][DOCKER_WORKLOAD_DELEGATION_ID_LABEL] == "workload-delegation-test"
    assert kwargs["labels"][DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL] == WORKLOAD_IDENTITY_TOKEN_FILE_PATH
    assert kwargs["labels"][DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL] == workload_identity_mount["Source"]
    workload_token_write_call = next(
        call
        for call in docker_client_mock.containers.create.call_args_list
        if call.kwargs.get("name", "").startswith("workload-token-write-")
    )
    assert workload_token_write_call.kwargs["command"] == [
        "sh",
        "-c",
        "mv /workload-identity-vol/token.tmp /workload-identity-vol/token && chmod 0444 /workload-identity-vol/token",
    ]


def test_docker_workload_delegation_expiry_covers_active_ttl(docker_job, test_job_step_with_auth_context):
    docker_job._execution_profile_config.ttl_seconds_active = 900
    before = datetime.datetime.now(datetime.timezone.utc)
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    with (
        patch.object(docker_job, "_write_workload_identity_subject_token"),
    ):
        docker_job._prepare_workload_identity_for_step(
            step=test_job_step_with_auth_context,
            workload_identity_volume_name="workload-token-volume",
        )

    after = datetime.datetime.now(datetime.timezone.utc)
    delegation = workload_delegation_store.register.call_args.args[0]
    expected_min = before + datetime.timedelta(seconds=900 + WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS)
    expected_max = after + datetime.timedelta(seconds=900 + WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS)
    assert expected_min <= delegation.expires_at <= expected_max
    assert delegation.revoked_at is None


def test_docker_workload_delegation_expiry_covers_the_step_ttl(docker_job, test_job_step_with_auth_context):
    """A step that may outlive the profile's TTL keeps its credentials for as long as it may run."""
    docker_job._execution_profile_config.ttl_seconds_active = 900
    test_job_step_with_auth_context.step_spec.lifecycle = StepLifecycle(ttl_seconds_active=7200)
    before = datetime.datetime.now(datetime.timezone.utc)
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    with patch.object(docker_job, "_write_workload_identity_subject_token"):
        docker_job._prepare_workload_identity_for_step(
            step=test_job_step_with_auth_context,
            workload_identity_volume_name="workload-token-volume",
        )

    delegation = workload_delegation_store.register.call_args.args[0]
    assert delegation.expires_at >= before + datetime.timedelta(seconds=7200 + WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS)


def test_docker_schedule_cleans_task_volumes_when_workload_identity_proof_token_fails(
    docker_job, docker_client_mock, test_job_step_with_auth_context
):
    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_token_exchange_auth_config()),
        patch(
            "nhx.core.jobs.controllers.backends.docker.build_docker_opaque_workload_delegation",
            side_effect=JobStorageError("proof failed"),
        ),
        pytest.raises(JobStorageError, match="proof failed"),
    ):
        docker_job.schedule_single_container(
            test_job_step_with_auth_context.step_spec.executor, test_job_step_with_auth_context
        )

    assert_created_task_volumes_cleaned_up(docker_client_mock)


def test_docker_schedule_cleans_task_volumes_when_workload_identity_registration_fails(
    docker_job, docker_client_mock, test_job_step_with_auth_context
):
    workload_delegation_store = workload_delegation_store_mock()
    workload_delegation_store.register.side_effect = JobStorageError("register failed")
    docker_job._workload_delegation_store = workload_delegation_store

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_token_exchange_auth_config()),
        patch.object(docker_job, "_write_workload_identity_subject_token") as write_token,
        pytest.raises(JobStorageError, match="register failed"),
    ):
        docker_job.schedule_single_container(
            test_job_step_with_auth_context.step_spec.executor, test_job_step_with_auth_context
        )

    write_token.assert_not_called()
    workload_delegation_store.revoke_by_id.assert_not_called()
    assert_created_task_volumes_cleaned_up(docker_client_mock)


def test_docker_schedule_cleans_task_volumes_and_revokes_delegation_when_workload_identity_write_fails(
    docker_job, docker_client_mock, test_job_step_with_auth_context
):
    expected_delegation_id = "workload-delegation-test"
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_token_exchange_auth_config()),
        patch.object(
            docker_job,
            "_write_workload_identity_subject_token",
            side_effect=RuntimeError("write failed"),
        ),
        pytest.raises(RuntimeError, match="write failed"),
    ):
        docker_job.schedule_single_container(
            test_job_step_with_auth_context.step_spec.executor, test_job_step_with_auth_context
        )

    workload_delegation_store.register.assert_called_once()
    workload_delegation_store.revoke_by_id.assert_called_once_with(expected_delegation_id)
    assert_created_task_volumes_cleaned_up(docker_client_mock)


def test_docker_workload_delegation_revoke_failure_is_attached_to_primary_exception(docker_job):
    primary_error = RuntimeError("schedule failed")
    workload_delegation_store = workload_delegation_store_mock()
    workload_delegation_store.revoke_by_id.side_effect = JobStorageError("revoke failed")
    docker_job._workload_delegation_store = workload_delegation_store

    docker_job._try_revoke_workload_delegation(
        "job:prepared-delegation",
        reason="container scheduling failure",
        cause=primary_error,
    )

    workload_delegation_store.revoke_by_id.assert_called_once_with("job:prepared-delegation")
    assert primary_error.__notes__ == [
        "Failed to revoke Docker workload delegation job:prepared-delegation "
        "after container scheduling failure: JobStorageError('revoke failed')"
    ]


def test_docker_workload_delegation_revoke_unexpected_error_propagates(docker_job):
    workload_delegation_store = workload_delegation_store_mock()
    workload_delegation_store.revoke_by_id.side_effect = TypeError("bug")
    docker_job._workload_delegation_store = workload_delegation_store

    with pytest.raises(TypeError, match="bug"):
        docker_job._try_revoke_workload_delegation(
            "job:prepared-delegation",
            reason="container scheduling failure",
        )


def test_docker_schedule_cleans_task_volumes_and_revokes_delegation_when_configure_fails(
    docker_job, docker_client_mock, test_job_step_with_auth_context
):
    expected_delegation_id = "workload-delegation-test"
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_token_exchange_auth_config()),
        patch.object(docker_job, "_write_workload_identity_subject_token") as write_token,
        patch.object(docker_job, "configure_container", side_effect=RuntimeError("configure failed")),
        pytest.raises(RuntimeError, match="configure failed"),
    ):
        docker_job.schedule_single_container(
            test_job_step_with_auth_context.step_spec.executor, test_job_step_with_auth_context
        )

    workload_delegation_store.register.assert_called_once()
    write_token.assert_called_once()
    workload_delegation_store.revoke_by_id.assert_called_once_with(expected_delegation_id)
    assert_created_task_volumes_cleaned_up(docker_client_mock)


def test_docker_schedule_cleans_task_volumes_and_revokes_delegation_when_submit_fails(
    docker_job, docker_client_mock, test_job_step_with_auth_context
):
    docker_job._container_run_threadpool = MagicMock()
    docker_job._container_run_threadpool.submit.side_effect = RuntimeError("submit failed")
    expected_delegation_id = "workload-delegation-test"
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_token_exchange_auth_config()),
        patch.object(docker_job, "_write_workload_identity_subject_token") as write_token,
        pytest.raises(RuntimeError, match="submit failed"),
    ):
        docker_job.schedule_single_container(
            test_job_step_with_auth_context.step_spec.executor, test_job_step_with_auth_context
        )

    workload_delegation_store.register.assert_called_once()
    write_token.assert_called_once()
    workload_delegation_store.revoke_by_id.assert_called_once_with(expected_delegation_id)
    assert_created_task_volumes_cleaned_up(docker_client_mock)
    assert docker_job._container_start_admission.acquire(blocking=False)
    docker_job._container_start_admission.release()


def test_docker_sync_does_not_restore_opaque_workload_token_refresher_from_container_labels(
    docker_job, docker_client_mock, test_job_step
):
    volume_name = "task-workload-identity-default-job-test-job-id-task-restored"
    container = MagicMock()
    container.name = "job-test-job-id-test-step"
    container.id = "workload-container-id"
    container.status = "running"
    container.attrs = {"State": {"Status": "running", "Running": True, "ExitCode": 0}, "HostConfig": {}}
    container.labels = owned_container_labels(
        {
            JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
            JOB_ID_LABEL: test_job_step.job,
            JOB_STEP_NAME_LABEL: test_job_step.name,
            JOB_TASK_ID_LABEL: "task-restored",
            JOB_TYPE_LABEL: JOB_TYPE_JOB,
            DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL: WORKLOAD_IDENTITY_TOKEN_FILE_PATH,
            DOCKER_WORKLOAD_DELEGATION_ID_LABEL: "workload-delegation-test",
            DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL: volume_name,
        }
    )

    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container

    test_job_step.status = HelixJobStatus.ACTIVE
    update = docker_job.sync(test_job_step)

    assert update.status == HelixJobStatus.ACTIVE


def test_docker_sync_does_not_restore_opaque_workload_token_refresher_from_mounted_volume(
    docker_job, docker_client_mock, test_job_step
):
    volume_name = "task-workload-identity-default-job-test-job-id-task-mounted"
    container = MagicMock()
    container.name = "job-test-job-id-test-step"
    container.id = "workload-container-id"
    container.status = "running"
    container.attrs = {
        "State": {"Status": "running", "Running": True, "ExitCode": 0},
        "HostConfig": {},
        "Mounts": [{"Type": "volume", "Destination": WORKLOAD_IDENTITY_VOLUME_PATH, "Name": volume_name}],
    }
    container.labels = owned_container_labels(
        {
            JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
            JOB_ID_LABEL: test_job_step.job,
            JOB_STEP_NAME_LABEL: test_job_step.name,
            JOB_TASK_ID_LABEL: "task-mounted",
            JOB_TYPE_LABEL: JOB_TYPE_JOB,
        }
    )

    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container

    test_job_step.status = HelixJobStatus.ACTIVE
    update = docker_job.sync(test_job_step)

    assert update.status == HelixJobStatus.ACTIVE


def test_docker_shutdown_closes_client(docker_job, docker_client_mock):
    close_calls_before_shutdown = docker_client_mock.close.call_count

    docker_job.shutdown()

    assert docker_client_mock.close.call_count == close_calls_before_shutdown + 1


def test_docker_job_execution_profile_config_has_no_workload_identity_surface():
    properties = DockerJobExecutionProfileConfig.model_json_schema()["properties"]

    assert "workload_identity" not in properties


def test_schedule_docker_gpu(mock_nemo_client, docker_client_mock):
    """Test GPU job scheduling defers when the pool is temporarily full."""

    gpus = 2
    gpu_executor_config = GPUExecutionProvider.model_validate(
        {
            "provider": "gpu",
            "profile": "default",
            "container": {
                "image": "hello-world:latest",
                "entrypoint": ["c1"],
            },
            "resources": {
                "num_gpus": gpus,
            },
            "config": {},
        }
    )

    step = HelixJobStepWithContext.model_validate(
        {
            "id": "test-step-id",
            "job": "job-test-job-id",
            "attempt_id": "test-job-attempt-id",
            "name": "test-step",
            "fileset": "test-logs-fileset",
            "workspace": "default",
            "step_spec": {
                "name": "test-step",
                "executor": gpu_executor_config.model_dump(),
                "config": {},
                "environment": [{"name": "ENV_VAR", "value": "test_value"}],
            },
            "status": "created",
        }
    )
    assert step is not None

    step_two = HelixJobStepWithContext.model_validate(
        {
            "id": "test-step-two-id",
            "job": "job-test-job-id",
            "attempt_id": "test-job-attempt-id",
            "name": "test-step-two",
            "fileset": "test-logs-fileset",
            "workspace": "default",
            "step_spec": {
                "name": "test-step",
                "executor": gpu_executor_config.model_dump(),
                "config": {},
                "environment": [{"name": "ENV_VAR", "value": "test_value"}],
            },
            "status": "created",
        }
    )
    assert step_two is not None

    step_three = HelixJobStepWithContext.model_validate(
        {
            "id": "test-step-three-id",
            "job": "job-test-job-id",
            "attempt_id": "test-job-attempt-id",
            "name": "test-step-three",
            "fileset": "test-logs-fileset",
            "workspace": "default",
            "step_spec": {
                "name": "test-step",
                "executor": gpu_executor_config.model_dump(),
                "config": {},
                "environment": [{"name": "ENV_VAR", "value": "test_value"}],
            },
            "status": "created",
        }
    )
    assert step_three is not None

    # Mock SharedResourceManager to provide GPU pool
    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        # Each step will request 2 GPUs. Make the third one fail.
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0, 2, 3, 6, 7])
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool

        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock

    # Whichever one is the third will defer until another step releases GPUs.
    with pytest.raises(SchedulingDeferred):
        executor.schedule(executor_config=gpu_executor_config, step=step)
        executor.schedule(executor_config=gpu_executor_config, step=step_two)
        executor.schedule(executor_config=gpu_executor_config, step=step_three)

    # Wait for background thread to complete
    executor._container_run_threadpool.shutdown(wait=True)
    executor._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Should call containers.create for init + job for each successful step, plus init for failed step
    # Step 1: init + job (2), Step 2: init + job (2), Step 3: init only (1) before GPU check fails
    assert docker_client_mock.containers.run.call_count == 0
    # One more than the steps need: the jobs-launcher is copied out of its image once, then reused
    assert docker_client_mock.containers.create.call_count == 6

    # Find the job containers (they have the hello-world image and entrypoint)
    all_create_calls = docker_client_mock.containers.create.call_args_list
    job_containers = []
    for call in all_create_calls:
        kwargs = call[1] if call[1] else call[0][0]
        if kwargs.get("image") == "hello-world:latest":
            job_containers.append(kwargs)

    # Should have 2 job containers (one for each step)
    assert len(job_containers) == 2

    assert job_containers[0]["entrypoint"] == ["/jobs-launcher", "run", "--", "c1"]
    assert job_containers[0]["shm_size"] == "16g"
    device_requests_0 = job_containers[0]["device_requests"]
    assert len(device_requests_0) == 1
    assert len(device_requests_0[0]["DeviceIDs"]) == 2

    assert job_containers[1]["entrypoint"] == ["/jobs-launcher", "run", "--", "c1"]
    assert job_containers[1]["shm_size"] == "16g"
    device_requests_1 = job_containers[1]["device_requests"]
    assert len(device_requests_1) == 1
    assert len(device_requests_1[0]["DeviceIDs"]) == 2

    assert set(device_requests_0[0]["DeviceIDs"]).intersection(set(device_requests_1[0]["DeviceIDs"])) == set()

    assert set(executor.gpu_pool.gpu_to_workload_id.keys()) == {0, 2, 3, 6, 7}

    all_steps = {"test-step-id", "test-step-two-id", "test-step-three-id"}
    pool_values = set(executor.gpu_pool.gpu_to_workload_id.values())
    assert len(pool_values.intersection(all_steps)) == 2
    assert len([v for v in executor.gpu_pool.gpu_to_workload_id.values() if v is None]) == 1


def test_gpu_configure_container_defers_when_pool_is_temporarily_full(mock_nemo_client, docker_client_mock):
    """Full but sufficient GPU pools should defer scheduling instead of erroring."""
    gpu_executor_config = GPUExecutionProvider.model_validate(
        {
            "provider": "gpu",
            "profile": "default",
            "container": {"image": "hello-world:latest"},
            "resources": {"num_gpus": 1},
            "config": {},
        }
    )

    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0])
        mock_pool.allocate_gpu("already-running", num_requested=1)
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool

        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock

    with pytest.raises(SchedulingDeferred, match="Not enough GPUs available"):
        executor.configure_container({"labels": {JOB_STEP_ID_LABEL: "deferred-step"}}, gpu_executor_config)

    assert executor.gpu_pool.gpu_to_workload_id == {0: "already-running"}


def test_gpu_configure_container_errors_when_request_exceeds_pool(mock_nemo_client, docker_client_mock):
    """GPU requests larger than the pool are permanent resource allocation errors."""
    gpu_executor_config = GPUExecutionProvider.model_validate(
        {
            "provider": "gpu",
            "profile": "default",
            "container": {"image": "hello-world:latest"},
            "resources": {"num_gpus": 2},
            "config": {},
        }
    )

    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0])
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool

        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock

    with pytest.raises(ResourceAllocationError, match="Requested 2"):
        executor.configure_container({"labels": {JOB_STEP_ID_LABEL: "oversized-step"}}, gpu_executor_config)

    assert executor.gpu_pool.gpu_to_workload_id == {0: None}


def test_gpu_cleanup_on_job_completion(mock_nemo_client, docker_client_mock):
    """Test that GPU resources are released when a job completes successfully."""

    gpu_executor_config = GPUExecutionProvider.model_validate(
        {
            "provider": "gpu",
            "profile": "default",
            "container": {
                "image": "test-gpu-image:latest",
            },
            "resources": {
                "num_gpus": 1,
            },
            "config": {},
        }
    )

    step = HelixJobStepWithContext.model_validate(
        {
            "id": "test-step-id",
            "job": "job-gpu-cleanup-test",
            "attempt_id": "test-job-attempt-id",
            "name": "gpu-test-step",
            "fileset": "test-logs-fileset",
            "workspace": "default",
            "step_spec": {
                "name": "gpu-test-step",
                "executor": gpu_executor_config.model_dump(),
                "config": {},
                "environment": [{"name": "ENV_VAR", "value": "test_value"}],
            },
            "status": "created",
        }
    )

    # Mock SharedResourceManager to provide GPU pool
    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0])
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool

        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock

    # Schedule the job - this should allocate GPU 0
    executor.schedule(executor_config=gpu_executor_config, step=step)

    # Wait for background thread to complete
    executor._container_run_threadpool.shutdown(wait=True)
    executor._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify GPU is allocated
    assert executor.gpu_pool.gpu_to_workload_id[0] == "test-step-id"

    # Setup container mock for sync - job completed successfully
    container_mock = MagicMock()
    container_mock.id = "test-container-id"
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": 0}}
    task_id = uuid.uuid4().hex
    container_mock.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: step.job,
        JOB_STEP_NAME_LABEL: step.name,
        JOB_STEP_ID_LABEL: step.id,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Clear side_effect so return_value takes precedence
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock
    docker_client_mock.containers.list.side_effect = None
    docker_client_mock.containers.list.return_value = [container_mock]

    # Update step status to ACTIVE (as scheduler would do)
    step.status = HelixJobStatus.ACTIVE

    # Sync the job
    update = executor.sync(step)

    # Verify job completed successfully
    assert update.status == "completed"

    # Mock the check_step_is_terminal method to return True for all containers
    # This allows the cleanup to proceed
    executor.check_step_is_terminal = MagicMock(side_effect=None, return_value=True)

    # Call cleanup_steps and verify GPU was released back to the pool.
    executor.cleanup_steps()
    assert set(executor.gpu_pool.gpu_to_workload_id.keys()) == {0}
    assert executor.gpu_pool.gpu_to_workload_id[0] is None


def test_gpu_cleanup_on_job_error(mock_nemo_client, docker_client_mock):
    """Test that GPU resources are released when a job fails with an error."""

    gpu_executor_config = GPUExecutionProvider.model_validate(
        {
            "provider": "gpu",
            "profile": "default",
            "container": {
                "image": "test-gpu-image:latest",
            },
            "resources": {
                "num_gpus": 1,
            },
            "config": {},
        }
    )

    step = HelixJobStepWithContext.model_validate(
        {
            "id": "test-step-id",
            "job": "job-gpu-error-test",
            "attempt_id": "test-job-attempt-id",
            "name": "gpu-error-step",
            "fileset": "test-logs-fileset",
            "workspace": "default",
            "step_spec": {
                "name": "gpu-error-step",
                "executor": gpu_executor_config.model_dump(),
                "config": {},
                "environment": [{"name": "ENV_VAR", "value": "test_value"}],
            },
            "status": "created",
        }
    )

    # Mock SharedResourceManager to provide GPU pool
    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0])
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool

        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock

    # Schedule the job - this should allocate GPU 0
    executor.schedule(executor_config=gpu_executor_config, step=step)

    # Wait for background thread to complete
    executor._container_run_threadpool.shutdown(wait=True)
    executor._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify GPU is allocated
    assert set(executor.gpu_pool.gpu_to_workload_id.keys()) == {0}
    assert executor.gpu_pool.gpu_to_workload_id[0] == "test-step-id"

    # Setup container mock for sync - job failed with exit code 1
    container_mock = MagicMock()
    container_mock.id = "test-container-id"
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": 1}}  # Non-zero exit code indicates error
    task_id = uuid.uuid4().hex
    container_mock.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: step.job,
        JOB_STEP_NAME_LABEL: step.name,
        JOB_STEP_ID_LABEL: step.id,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }
    # Error-path status derivation reads container.logs(...).decode() for error_stack.
    container_mock.logs.return_value = b"boom"

    # Clear side_effect so return_value takes precedence
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock
    docker_client_mock.containers.list.side_effect = None
    docker_client_mock.containers.list.return_value = [container_mock]

    # Update step status to ACTIVE (as scheduler would do)
    step.status = HelixJobStatus.ACTIVE

    # Sync the job - this should detect error and release the GPU
    update = executor.sync(step)

    # Verify job failed with error
    assert update.status == "error"

    # Mock the check_step_is_terminal method to return True for all containers
    # This allows the cleanup to proceed
    executor.check_step_is_terminal = MagicMock(side_effect=None, return_value=True)

    # Call cleanup_steps and verify GPU was released back to the pool even though job failed
    executor.cleanup_steps()
    assert set(executor.gpu_pool.gpu_to_workload_id.keys()) == {0}
    assert executor.gpu_pool.gpu_to_workload_id[0] is None


def _gpu_executor_config(num_gpus: int = 1) -> GPUExecutionProvider:
    return GPUExecutionProvider.model_validate(
        {
            "provider": "gpu",
            "profile": "default",
            "container": {
                "image": "test-gpu-image:latest",
            },
            "resources": {
                "num_gpus": num_gpus,
            },
            "config": {},
        }
    )


def _gpu_step(
    *,
    step_id: str = "test-gpu-step-id",
    job: str = "test-gpu-job",
    name: str = "gpu-step",
    status: HelixJobStatus | str = HelixJobStatus.CREATED,
) -> HelixJobStepWithContext:
    gpu_executor_config = _gpu_executor_config()
    return HelixJobStepWithContext.model_validate(
        {
            "id": step_id,
            "job": job,
            "attempt_id": "test-job-attempt-id",
            "name": name,
            "fileset": "test-logs-fileset",
            "workspace": "default",
            "step_spec": {
                "name": name,
                "executor": gpu_executor_config.model_dump(),
                "config": {},
                "environment": [],
            },
            "status": status,
        }
    )


def _gpu_backend(mock_nemo_client, docker_client_mock) -> GPUDockerJobBackend:
    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0])
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool

        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock
        return executor


def _gpu_container(
    step: HelixJobStepWithContext,
    *,
    status: str = "exited",
    exit_code: int = 0,
    finished_at: str | None = None,
    task_id: str = "task-gpu-step",
) -> MagicMock:
    container = MagicMock()
    container.name = f"{step.job}-{step.name}"
    container.id = f"container-{step.id}"
    container.status = status
    container.attrs = {
        "State": {
            "ExitCode": exit_code,
            "FinishedAt": finished_at or datetime.datetime.now(datetime.UTC).isoformat(),
        },
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    container.labels = {
        **step_identity_labels(step),
        JOB_STEP_NAME_LABEL: step.name,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_EXECUTION_BACKEND_LABEL: "docker",
        JOB_EXECUTION_PROFILE_LABEL: "default",
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }
    return container


def test_gpu_pool_released_when_deleted_step_stops_scheduling(mock_nemo_client, docker_client_mock):
    """A deleted step before container start must not leave its GPU allocation orphaned."""
    step = _gpu_step(step_id="deleted-step-id", job="job-deleted-before-start", name="gpu-deleted-step")
    executor = _gpu_backend(mock_nemo_client, docker_client_mock)

    executor.gpu_pool.allocate_gpu(step.id)
    assert executor.gpu_pool.gpu_to_workload_id[0] == step.id

    executor.get_step_safe = MagicMock(return_value=None)

    assert executor.cancel_scheduling(step) is True
    executor.get_step_safe.assert_called_once_with(
        step_name=step.name,
        job=step.job,
        workspace=step.workspace,
        attempt_id=step.attempt_id,
    )
    assert executor.gpu_pool.gpu_to_workload_id[0] is None
    executor._jobs.update_job_step_status.assert_not_called()


@pytest.mark.parametrize("terminal_status", [HelixJobStatus.CANCELLED, HelixJobStatus.PAUSED])
def test_gpu_pool_released_when_cancel_scheduling_sees_terminal_step(
    mock_nemo_client, docker_client_mock, terminal_status
):
    step = _gpu_step(step_id=f"{terminal_status.value}-step-id")
    executor = _gpu_backend(mock_nemo_client, docker_client_mock)
    refreshed_step = MagicMock()
    refreshed_step.status = terminal_status

    executor.gpu_pool.allocate_gpu(step.id)
    executor.get_step_safe = MagicMock(return_value=refreshed_step)

    assert executor.cancel_scheduling(step) is True
    assert executor.gpu_pool.gpu_to_workload_id[0] is None
    executor._jobs.update_job_step_status.assert_not_called()


@pytest.mark.parametrize(
    "refreshed_status,expected_update_status",
    [
        (HelixJobStatus.CANCELLED, None),
        (HelixJobStatus.PAUSED, None),
        (HelixJobStatus.CANCELLING, HelixJobStatus.CANCELLED),
        (HelixJobStatus.PAUSING, HelixJobStatus.PAUSED),
    ],
)
def test_gpu_pool_released_when_cancel_scheduling_removes_created_container_before_release(
    mock_nemo_client, docker_client_mock, refreshed_status, expected_update_status
):
    step = _gpu_step(step_id=f"{refreshed_status.value}-created-container-step-id")
    executor = _gpu_backend(mock_nemo_client, docker_client_mock)
    container_mock = _gpu_container(step, status="created", task_id="task-pre-start-stop")
    refreshed_step = MagicMock()
    refreshed_step.status = refreshed_status

    executor.gpu_pool.allocate_gpu(step.id)
    assert executor.gpu_pool.gpu_to_workload_id[0] == step.id

    def assert_remove_before_release(*, force: bool) -> None:
        assert force is True
        assert executor.gpu_pool.gpu_to_workload_id[0] == step.id

    container_mock.remove.side_effect = assert_remove_before_release
    executor.get_step_safe = MagicMock(return_value=refreshed_step)

    assert executor.cancel_scheduling(step, created_container=container_mock) is True

    container_mock.remove.assert_called_once_with(force=True)
    assert executor.gpu_pool.gpu_to_workload_id[0] is None
    assert executor.gpu_pool.allocate_gpu("next-step-id") == [0]
    if expected_update_status is None:
        executor._jobs.update_job_step_status.assert_not_called()
    else:
        executor._jobs.update_job_step_status.assert_called_once()
        assert executor._jobs.update_job_step_status.call_args.kwargs["body"].status == expected_update_status


def test_gpu_pool_released_when_cancel_scheduling_status_update_loses_step(mock_nemo_client, docker_client_mock):
    step = _gpu_step(step_id="cancelling-lost-step-id")
    executor = _gpu_backend(mock_nemo_client, docker_client_mock)
    refreshed_step = MagicMock()
    refreshed_step.status = HelixJobStatus.CANCELLING

    executor.gpu_pool.allocate_gpu(step.id)
    executor.get_step_safe = MagicMock(return_value=refreshed_step)
    executor._jobs.update_job_step_status.side_effect = ClientNotFoundError(httpx.Response(404, text="missing"))

    assert executor.cancel_scheduling(step) is True
    assert executor.gpu_pool.gpu_to_workload_id[0] is None
    executor._jobs.update_job_step_status.assert_called_once()


def test_gpu_sync_releases_allocation_when_step_pauses(mock_nemo_client, docker_client_mock):
    """A paused step has no container, so its GPU allocation has to be released before resume."""
    step_id = "paused-step-id"
    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0])
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool
        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock

    executor.gpu_pool.allocate_gpu(step_id)
    assert executor.gpu_pool.gpu_to_workload_id[0] == step_id
    step = MagicMock()
    step.id = step_id
    with patch.object(executor, "_sync", return_value=JobUpdate(status=HelixJobStatus.PAUSED)):
        executor.sync(step)
    assert executor.gpu_pool.gpu_to_workload_id[0] is None


def test_gpu_cleanup_releases_deleted_step_container_without_terminal_sync(mock_nemo_client, docker_client_mock):
    """Cleanup after job deletion releases GPUs even when terminal sync never saw the step."""
    step_id = "deleted-terminal-step-id"

    with patch("nhx.core.jobs.controllers.backends.docker.SharedResourceManager") as mock_srm:
        mock_pool = DockerGPUPool(reserved_gpu_device_ids=[0])
        mock_srm.get_instance.return_value.get_gpu_pool.return_value = mock_pool

        executor = GPUDockerJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=DockerJobExecutionProfileConfig(
                storage=DockerJobStorageConfig(volume_name="test_jobs_storage"),
            ),
            profile_name="default",
        )
        executor._client = docker_client_mock

    executor.gpu_pool.allocate_gpu(step_id)
    assert executor.gpu_pool.gpu_to_workload_id[0] == step_id
    executor._execution_profile_config.cleanup_completed_jobs_immediately = True

    container_mock = MagicMock()
    container_mock.name = "job-deleted-before-sync-gpu-step"
    container_mock.id = "deleted-terminal-container-id"
    container_mock.status = "exited"
    container_mock.attrs = {
        "State": {"ExitCode": 0, "FinishedAt": datetime.datetime.now(datetime.UTC).isoformat()},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    container_mock.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "job-deleted-before-sync",
        JOB_STEP_NAME_LABEL: "gpu-step",
        JOB_STEP_ID_LABEL: step_id,
        JOB_TASK_ID_LABEL: "task-deleted-step",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_EXECUTION_BACKEND_LABEL: "docker",
        JOB_EXECUTION_PROFILE_LABEL: "default",
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    docker_client_mock.containers.list.return_value = [container_mock]
    executor.check_step_is_terminal = MagicMock(return_value=True)

    executor.cleanup_steps()

    assert executor.gpu_pool.gpu_to_workload_id[0] is None
    container_mock.remove.assert_called_once_with(force=True)


def test_gpu_cleanup_releases_retained_deleted_step_container_without_terminal_sync(
    mock_nemo_client, docker_client_mock
):
    """Retained terminal containers must free GPUs before the cleanup TTL expires."""
    step = _gpu_step(
        step_id="retained-deleted-terminal-step-id",
        job="job-retained-deleted-before-sync",
        name="gpu-step",
    )
    executor = _gpu_backend(mock_nemo_client, docker_client_mock)
    executor._execution_profile_config.cleanup_completed_jobs_immediately = False
    executor._execution_profile_config.ttl_seconds_after_finished = 300

    executor.gpu_pool.allocate_gpu(step.id)
    assert executor.gpu_pool.gpu_to_workload_id[0] == step.id

    recent_finished_at = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=10)).isoformat()
    container_mock = _gpu_container(step, finished_at=recent_finished_at, task_id="task-retained-deleted-step")
    docker_client_mock.containers.list.return_value = [container_mock]
    executor.check_step_is_terminal = MagicMock(return_value=True)

    executor.cleanup_steps()

    assert executor.gpu_pool.gpu_to_workload_id[0] is None
    container_mock.remove.assert_not_called()


def test_gpu_pool_released_when_failed_schedule_after_configure_container(
    mock_nemo_client, docker_client_mock, mock_platform_config
):
    step = _gpu_step(step_id="submit-failed-step-id", job="job-submit-failed")
    executor = _gpu_backend(mock_nemo_client, docker_client_mock)
    executor._container_run_threadpool = MagicMock()
    executor._container_run_threadpool.submit.side_effect = RuntimeError("threadpool unavailable")

    acquired = 0
    final_acquired = False
    try:
        for _ in range(DOCKER_CONTAINER_START_WORKERS - 1):
            assert executor._container_start_admission.acquire(blocking=False)
            acquired += 1

        with (
            patch("nhx.core.jobs.controllers.backends.docker.get_platform_config", return_value=mock_platform_config),
            pytest.raises(RuntimeError, match="threadpool unavailable"),
        ):
            executor.schedule_single_container(_gpu_executor_config(), step)

        assert executor.gpu_pool.gpu_to_workload_id[0] is None
        final_acquired = executor._container_start_admission.acquire(blocking=False)
        assert final_acquired
    finally:
        if final_acquired:
            executor._container_start_admission.release()
        for _ in range(acquired):
            executor._container_start_admission.release()


def test_gpu_failed_schedule_removes_created_container_before_releasing_pool(mock_nemo_client, docker_client_mock):
    step = _gpu_step(step_id="run-failed-created-container-step-id", job="job-run-failed")
    executor = _gpu_backend(mock_nemo_client, docker_client_mock)
    container_mock = _gpu_container(step, status="created", task_id="task-run-failed")

    executor.gpu_pool.allocate_gpu(step.id)
    assert executor.gpu_pool.gpu_to_workload_id[0] == step.id

    def assert_remove_before_release(*, force: bool) -> None:
        assert force is True
        assert executor.gpu_pool.gpu_to_workload_id[0] == step.id

    container_mock.remove.side_effect = assert_remove_before_release

    assert executor._container_start_admission.acquire(blocking=False)
    executor._run_container_in_thread = MagicMock(
        side_effect=FailedToScheduleError("container failed", error_details={"message": "container failed"})
    )
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    executor.run_container(step, {})

    container_mock.remove.assert_called_once_with(force=True)
    assert executor.gpu_pool.gpu_to_workload_id[0] is None
    assert executor._container_start_admission.acquire(blocking=False)
    executor._container_start_admission.release()


def test_ensure_volume_creates_when_test_missing(docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step):
    """Test that _ensure_job_storage creates a volume when one doesn't exist."""

    # Mock volume doesn't exist (raises NotFound)
    docker_client_mock.volumes.get.side_effect = NotFound("Volume not found")

    # Mock the created volume
    mock_volume = MagicMock()
    docker_client_mock.volumes.create.return_value = mock_volume

    task_id = "test-task-id"

    # Call the method - should not raise an exception
    # Ensure storage config is not None
    docker_job._execution_profile_config.storage = DockerJobStorageConfig(
        volume_name="test_jobs_storage", volume_permissions_image=DEFAULT_VOLUME_PERMISSIONS_IMAGE
    )
    docker_job.ensure_job_storage(
        docker_job._execution_profile_config.storage.volume_name,
        docker_job._execution_profile_config.storage.volume_permissions_image,
        test_job_step.workspace,
        test_job_step.job,
        task_id,
        "{}",  # step_config_json required
    )

    # Verify volume lookup was attempted and volumes were created
    docker_client_mock.volumes.get.assert_called_once_with("test_jobs_storage")
    assert docker_client_mock.volumes.create.call_count == 3
    docker_client_mock.volumes.create.assert_any_call("test_jobs_storage")
    docker_client_mock.volumes.create.assert_any_call(
        f"task-storage-{test_job_step.workspace}-{test_job_step.job}-{task_id}"
    )
    docker_client_mock.volumes.create.assert_any_call(
        f"task-config-{test_job_step.workspace}-{test_job_step.job}-{task_id}"
    )


def test_ensure_volume_creates_job_subdirectories(
    docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step_with_persistence
):
    """Test that _ensure_job_storage creates job-specific subdirectories in existing volume."""

    volume_name = "test_jobs_storage"
    workspace = test_job_step_with_persistence.workspace
    job_id = test_job_step_with_persistence.job
    task_id = "test-task-id"
    task_volume_name = f"task-storage-{workspace}-{job_id}-{task_id}"

    # Ensure storage config is not None
    docker_job._execution_profile_config.storage = DockerJobStorageConfig(
        volume_name=volume_name, volume_permissions_image=DEFAULT_VOLUME_PERMISSIONS_IMAGE
    )
    docker_job.ensure_job_storage(
        docker_job._execution_profile_config.storage.volume_name,
        docker_job._execution_profile_config.storage.volume_permissions_image,
        test_job_step_with_persistence.workspace,
        test_job_step_with_persistence.job,
        task_id,
        "{}",  # step_config_json required
    )

    # Verify volume existence was checked
    docker_client_mock.volumes.get.assert_called_once_with(volume_name)

    # Verify task storage and config volumes were created
    assert docker_client_mock.volumes.create.call_count == 2
    docker_client_mock.volumes.create.assert_any_call(task_volume_name)
    docker_client_mock.volumes.create.assert_any_call(f"task-config-{workspace}-{job_id}-{task_id}")

    # Verify init container was created (not run)
    docker_client_mock.containers.create.assert_called_once()
    call_args = docker_client_mock.containers.create.call_args
    kwargs = call_args[1] if call_args[1] else call_args[0][0]

    # Verify init container specifics
    assert kwargs["image"] == DEFAULT_VOLUME_PERMISSIONS_IMAGE
    assert kwargs["name"] == f"job-init-{workspace}-{job_id}-{task_id}"
    assert kwargs["volumes"] == {
        volume_name: {"bind": "/job-vol", "mode": "rw"},
        task_volume_name: {"bind": "/task-vol", "mode": "rw"},
        f"task-config-{workspace}-{job_id}-{task_id}": {"bind": "/config-vol", "mode": "rw"},
    }


def test_ensure_volume_creates_job_without_persistence(
    docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step
):
    """Test that _ensure_job_storage creates job-specific subdirectories in existing volume."""

    workspace = test_job_step.workspace
    job_id = test_job_step.job
    task_id = "test-task-id"
    task_volume_name = f"task-storage-{workspace}-{job_id}-{task_id}"

    # Ensure storage config is not None
    docker_job._execution_profile_config.storage = DockerJobStorageConfig(
        volume_permissions_image=DEFAULT_VOLUME_PERMISSIONS_IMAGE
    )
    docker_job.ensure_job_storage(
        "",  # Use empty string to simulate no persistent storage volume
        docker_job._execution_profile_config.storage.volume_permissions_image,
        test_job_step.workspace,
        test_job_step.job,
        task_id,
        "{}",  # step_config_json required
    )

    # Verify volume existence was not checked for the persistent storage volume
    docker_client_mock.volumes.get.assert_not_called()

    # Verify task storage and config volumes were created
    assert docker_client_mock.volumes.create.call_count == 2
    docker_client_mock.volumes.create.assert_any_call(task_volume_name)
    docker_client_mock.volumes.create.assert_any_call(f"task-config-{workspace}-{job_id}-{task_id}")

    # Verify init container was created (not run)
    docker_client_mock.containers.create.assert_called_once()
    call_args = docker_client_mock.containers.create.call_args
    kwargs = call_args[1] if call_args[1] else call_args[0][0]

    # Verify init container specifics
    assert kwargs["image"] == DEFAULT_VOLUME_PERMISSIONS_IMAGE
    assert kwargs["name"] == f"job-init-{workspace}-{job_id}-{task_id}"
    assert kwargs["volumes"] == {
        task_volume_name: {"bind": "/task-vol", "mode": "rw"},
        f"task-config-{workspace}-{job_id}-{task_id}": {"bind": "/config-vol", "mode": "rw"},
    }


def test_schedule_with_shared_storage_mounts(
    docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step_with_persistence
):
    """Test that job scheduling uses volume mounts with subpaths for shared storage isolation."""
    step_spec = test_job_step_with_persistence.step_spec
    executor_config = step_spec.executor

    docker_job.schedule(executor_config, test_job_step_with_persistence)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify containers were created: init container + job container
    assert docker_client_mock.containers.run.call_count == 0
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Analyze the init container call (first create call)
    init_call_args = docker_client_mock.containers.create.call_args_list[0]
    init_kwargs = init_call_args[1] if init_call_args[1] else init_call_args[0][0]
    assert init_kwargs["image"] == DEFAULT_VOLUME_PERMISSIONS_IMAGE
    assert init_kwargs["name"].startswith(
        f"job-init-{test_job_step_with_persistence.workspace}-{test_job_step_with_persistence.job}-"
    )

    # Analyze the job container call (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    job_container_args = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    assert "mounts" in job_container_args
    mounts = job_container_args["mounts"]

    # Verify the three expected mounts: job storage, task storage, and config storage
    assert len(mounts) == 3

    mount_targets = {m["Target"] for m in mounts}
    assert "/var/test" in mount_targets  # job storage path
    assert "/var/tmp" in mount_targets  # task storage path

    # Verify job storage mount uses subpath for isolation
    storage_mount = next(m for m in mounts if m["Target"] == "/var/test")
    assert storage_mount["Type"] == "volume"
    assert storage_mount["Source"] == "test_jobs_storage"

    # Verify task storage mount uses named volume (not anonymous) and env var path
    task_storage_mount = next(m for m in mounts if m["Target"] == "/var/tmp")
    assert task_storage_mount["Type"] == "volume"
    assert task_storage_mount["Source"].startswith(
        f"task-storage-{test_job_step_with_persistence.workspace}-{test_job_step_with_persistence.job}-"
    )


def test_schedule_with_persistent_storage_adds_label(
    docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step_with_persistence
):
    """Test that containers using persistent storage are labeled with JOB_USES_PERSISTENT_STORAGE_LABEL."""
    step_spec = test_job_step_with_persistence.step_spec
    executor_config = step_spec.executor

    docker_job.schedule(executor_config, test_job_step_with_persistence)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify containers were created: init container + job container
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Analyze the job container call (second create call)
    create_call_args = docker_client_mock.containers.create.call_args
    job_container_args = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    # Verify the persistent storage label is set
    assert "labels" in job_container_args
    labels = job_container_args["labels"]
    assert JOB_USES_PERSISTENT_STORAGE_LABEL in labels
    assert labels[JOB_USES_PERSISTENT_STORAGE_LABEL] == "true"


def test_schedule_without_persistent_storage_no_label(
    docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step
):
    """Test that containers NOT using persistent storage have JOB_USES_PERSISTENT_STORAGE_LABEL set to 'false'."""
    step_spec = test_job_step.step_spec
    executor_config = step_spec.executor

    docker_job.schedule(executor_config, test_job_step)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify containers were created: init container + job container
    # Note: init container is always created for task storage and config setup
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Analyze the job container call (second create call)
    create_call_args = docker_client_mock.containers.create.call_args
    job_container_args = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    # Verify the persistent storage label is always set; "false" when not using persistent storage
    assert "labels" in job_container_args
    labels = job_container_args["labels"]
    assert JOB_USES_PERSISTENT_STORAGE_LABEL in labels
    assert labels[JOB_USES_PERSISTENT_STORAGE_LABEL] == "false"


def test_schedule_additional_volume_mounts(docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step):
    """Test that job scheduling includes additional volume mounts specified in executor config."""
    step_spec = test_job_step.step_spec

    # Add additional volume mounts to executor config
    docker_job._execution_profile_config.storage = DockerJobStorageConfig(
        volume_name="test_jobs_storage",
        volume_permissions_image=DEFAULT_VOLUME_PERMISSIONS_IMAGE,
        additional_volume_mounts=[
            DockerVolumeMount(
                volume_name="custom-volume",
                mount_path="/container/path/custom",
            ),
        ],
    )

    docker_job.schedule(step_spec.executor, test_job_step)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Verify containers were created: init container + job container
    assert docker_client_mock.containers.run.call_count == 0
    # Init container, the one-time container the jobs-launcher is copied from, and the job container
    assert docker_client_mock.containers.create.call_count == 3

    # Analyze the job container call (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    job_container_args = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    assert "mounts" in job_container_args
    mounts = job_container_args["mounts"]

    # Verify that additional mounts are included
    mount_targets = {m["Target"] for m in mounts}
    assert "/container/path/custom" in mount_targets
    # Writable unless the executor asks otherwise.
    custom = next(m for m in mounts if m["Target"] == "/container/path/custom")
    assert custom["ReadOnly"] is False


def test_schedule_mounts_an_additional_volume_read_only_when_asked(
    docker_job: CPUDockerJobBackend, docker_client_mock, test_job_step
):
    # A volume of shared trust material, such as a deployment's CA bundle, must not be changeable
    # by the job code it is mounted into.
    step_spec = test_job_step.step_spec
    docker_job._execution_profile_config.storage = DockerJobStorageConfig(
        volume_name="test_jobs_storage",
        volume_permissions_image=DEFAULT_VOLUME_PERMISSIONS_IMAGE,
        additional_volume_mounts=[
            DockerVolumeMount(volume_name="gateway-ca", mount_path="/etc/nhx/gateway-ca", read_only=True),
        ],
    )

    docker_job.schedule(step_spec.executor, test_job_step)
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()

    create_call_args = docker_client_mock.containers.create.call_args
    job_container_args = create_call_args[1] if create_call_args[1] else create_call_args[0][0]
    ca_mount = next(m for m in job_container_args["mounts"] if m["Target"] == "/etc/nhx/gateway-ca")
    assert ca_mount["ReadOnly"] is True
    assert ca_mount["Source"] == "gateway-ca"


@pytest.mark.parametrize(
    "step_status,expected_result,should_update_status,expected_final_status,expected_message",
    [
        # Terminal states - should return True but not update status
        (HelixJobStatus.CANCELLED, True, False, None, None),
        (HelixJobStatus.PAUSED, True, False, None, None),
        # Transition states - should return True and update status
        (
            HelixJobStatus.CANCELLING,
            True,
            True,
            HelixJobStatus.CANCELLED,
            "Job is cancelled, not creating container",
        ),
        (HelixJobStatus.PAUSING, True, True, HelixJobStatus.PAUSED, "Job is paused, not creating container"),
        # Non-cancelling/pausing states - should return False and not update status
        (HelixJobStatus.ACTIVE, False, False, None, None),
        (HelixJobStatus.PENDING, False, False, None, None),
        (HelixJobStatus.COMPLETED, False, False, None, None),
        (HelixJobStatus.ERROR, False, False, None, None),
    ],
)
def test_cancel_scheduling(
    docker_job,
    mock_jobs_client,
    test_job_step,
    step_status,
    expected_result,
    should_update_status,
    expected_final_status,
    expected_message,
):
    """Test cancel_scheduling behavior for different step statuses."""
    # Mock the retrieved step with the specified status. get_step fetches it via
    # the typed client's get_job_step(...).data().
    mock_refreshed_step = MagicMock()
    mock_refreshed_step.status = step_status.value
    mock_jobs_client.get_job_step.return_value = data_response(mock_refreshed_step)

    result = docker_job.cancel_scheduling(test_job_step)

    # Verify result matches expectation
    assert result is expected_result

    # Verify the step was fetched via the typed client (get_step -> get_job_step)
    mock_jobs_client.get_job_step.assert_called_once_with(
        name=test_job_step.name,
        workspace=test_job_step.workspace,
        job=test_job_step.job,
        attempt=test_job_step.attempt_id,
    )

    if should_update_status:
        # Verify update_job_step_status was called with the expected status/details in the body.
        mock_jobs_client.update_job_step_status.assert_called_once()
        call = mock_jobs_client.update_job_step_status.call_args
        assert call.kwargs["name"] == test_job_step.name
        assert call.kwargs["workspace"] == test_job_step.workspace
        assert call.kwargs["job"] == test_job_step.job
        assert call.kwargs["body"].status == expected_final_status
        assert call.kwargs["body"].status_details == {"message": expected_message}
    else:
        # Verify update_job_step_status was NOT called
        mock_jobs_client.update_job_step_status.assert_not_called()


@pytest.mark.parametrize("cleanup_completed_jobs_immediately", [True, False])
def test_cleanup_steps_by_ttl(docker_job, docker_client_mock, test_job_step, cleanup_completed_jobs_immediately):
    """Test cleanup_steps removes containers based on exit code and configuration."""
    # Set the cleanup configuration
    docker_job._execution_profile_config.cleanup_completed_jobs_immediately = cleanup_completed_jobs_immediately

    # Use a recent timestamp (5 minutes ago) so TTL-based cleanup doesn't trigger
    recent_time = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=5)).isoformat()

    # Make an older timestamp (120 minutes ago) so TTL-based cleanup does trigger
    older_time = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=120)).isoformat()

    # Mock the step terminal check to allow container cleanup to proceed.
    docker_job.check_step_is_terminal = MagicMock(return_value=True)

    # Create mock container that exited normally (exit code 0)
    mock_container_success = MagicMock()
    mock_container_success.name = "test-container-success"
    mock_container_success.id = "success-container-id"
    mock_container_success.status = "exited"
    mock_container_success.attrs = {
        "State": {"ExitCode": 0, "FinishedAt": recent_time},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    mock_container_success.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
        JOB_TASK_ID_LABEL: "task-success",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Create mock container that was killed (exit code 137 - SIGKILL)
    mock_container_killed = MagicMock()
    mock_container_killed.name = "test-container-killed"
    mock_container_killed.id = "killed-container-id"
    mock_container_killed.status = "exited"
    mock_container_killed.attrs = {
        "State": {"ExitCode": 137, "FinishedAt": recent_time},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    mock_container_killed.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
        JOB_TASK_ID_LABEL: "task-killed",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Create mock container that exited with error (exit code 1)
    mock_container_error = MagicMock()
    mock_container_error.name = "test-container-error"
    mock_container_error.id = "error-container-id"
    mock_container_error.status = "exited"
    mock_container_error.attrs = {
        "State": {"ExitCode": 1, "FinishedAt": recent_time},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    mock_container_error.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
        JOB_TASK_ID_LABEL: "task-error",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Create mock container that exited with error (exit code 1)
    mock_container_old_error = MagicMock()
    mock_container_old_error.name = "test-container-old-error"
    mock_container_old_error.id = "old-error-container-id"
    mock_container_old_error.status = "exited"
    mock_container_old_error.attrs = {
        "State": {"ExitCode": 1, "FinishedAt": older_time},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    mock_container_old_error.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
        JOB_TASK_ID_LABEL: "task-old-error",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Create mock container that is still running
    mock_container_running = MagicMock()
    mock_container_running.name = "test-container-running"
    mock_container_running.id = "running-container-id"
    mock_container_running.status = "running"
    mock_container_running.attrs = {"State": {"ExitCode": 0}}
    mock_container_running.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
        JOB_TASK_ID_LABEL: "task-running",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Mock containers.list to return our test containers
    docker_client_mock.containers.list.return_value = [
        mock_container_success,
        mock_container_killed,
        mock_container_error,
        mock_container_running,
        mock_container_old_error,
    ]

    # Mock the network operations
    mock_network = MagicMock()
    docker_client_mock.networks.get.return_value = mock_network

    # Mock volume operations
    mock_volume = MagicMock()
    docker_client_mock.volumes.get.return_value = mock_volume

    # Run cleanup
    docker_job.cleanup_steps()

    # Verify containers.list was called with owner-scoped filters.
    docker_client_mock.containers.list.assert_called_once_with(
        all=True,
        filters={
            "label": [
                f"{JOB_MANAGED_BY_LABEL}={JOB_MANAGED_BY_JOBS_CONTROLLER}",
                f"{JOB_CONTROLLER_INSTANCE_ID_LABEL}={TEST_JOBS_CONTROLLER_INSTANCE_ID}",
                f"{JOB_EXECUTION_BACKEND_LABEL}=docker",
                f"{JOB_EXECUTION_PROFILE_LABEL}=default",
            ]
        },
        ignore_removed=True,
    )

    if cleanup_completed_jobs_immediately:
        # Should remove containers with exit codes 0 and 137, but not the error container (exit code 1)
        assert mock_container_success.remove.call_count == 1
        mock_container_success.remove.assert_called_with(force=True)

        assert mock_container_killed.remove.call_count == 1
        mock_container_killed.remove.assert_called_with(force=True)

        assert mock_container_old_error.remove.call_count == 1
        mock_container_old_error.remove.assert_called_with(force=True)

        # Container with error exit code should NOT be removed immediately
        mock_container_error.remove.assert_not_called()

        # Running container should NOT be processed at all (not removed)
        mock_container_running.remove.assert_not_called()

        # Verify task storage and config volumes were cleaned up for successful containers (2 volumes per task)
        assert docker_client_mock.volumes.get.call_count == 9
        docker_client_mock.volumes.get.assert_any_call("task-storage-default-test-job-id-task-success")
        docker_client_mock.volumes.get.assert_any_call("task-config-default-test-job-id-task-success")
        docker_client_mock.volumes.get.assert_any_call("task-workload-identity-default-test-job-id-task-success")
        docker_client_mock.volumes.get.assert_any_call("task-storage-default-test-job-id-task-killed")
        docker_client_mock.volumes.get.assert_any_call("task-config-default-test-job-id-task-killed")
        docker_client_mock.volumes.get.assert_any_call("task-workload-identity-default-test-job-id-task-killed")
        docker_client_mock.volumes.get.assert_any_call("task-storage-default-test-job-id-task-old-error")
        docker_client_mock.volumes.get.assert_any_call("task-config-default-test-job-id-task-old-error")
        docker_client_mock.volumes.get.assert_any_call("task-workload-identity-default-test-job-id-task-old-error")
    else:
        # When cleanup_completed_jobs_immediately is False, no containers should be removed
        mock_container_success.remove.assert_not_called()
        mock_container_killed.remove.assert_not_called()
        mock_container_error.remove.assert_not_called()
        mock_container_running.remove.assert_not_called()

        assert mock_container_old_error.remove.call_count == 1
        mock_container_old_error.remove.assert_called_with(force=True)

        assert docker_client_mock.volumes.get.call_count == 3
        docker_client_mock.volumes.get.assert_any_call("task-storage-default-test-job-id-task-old-error")
        docker_client_mock.volumes.get.assert_any_call("task-config-default-test-job-id-task-old-error")
        docker_client_mock.volumes.get.assert_any_call("task-workload-identity-default-test-job-id-task-old-error")

    # Network cleanup should happen for all exited containers regardless of exit code
    assert mock_network.disconnect.call_count == 4  # success, killed, and error containers
    mock_network.disconnect.assert_any_call(mock_container_success)
    mock_network.disconnect.assert_any_call(mock_container_killed)
    mock_network.disconnect.assert_any_call(mock_container_error)
    mock_network.disconnect.assert_any_call(mock_container_old_error)


def test_cleanup_steps_skips_different_owner_container_before_jobs_api_check(docker_job, docker_client_mock):
    other_owner = MagicMock()
    other_owner.name = "other-owner-container"
    other_owner.id = "other-owner-container-id"
    other_owner.status = "exited"
    other_owner.attrs = {
        "State": {"ExitCode": 0, "FinishedAt": datetime.datetime.now(datetime.UTC).isoformat()},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    other_owner.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "other-job",
        JOB_STEP_NAME_LABEL: "other-step",
        JOB_TASK_ID_LABEL: "other-task",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: "other-owner",
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }
    docker_client_mock.containers.list.return_value = [other_owner]
    docker_job.check_step_is_terminal = MagicMock(return_value=True)

    docker_job.cleanup_steps()

    docker_job.check_step_is_terminal.assert_not_called()
    other_owner.remove.assert_not_called()


def test_cleanup_steps_skips_legacy_container_without_owner_label(docker_job, docker_client_mock):
    legacy = MagicMock()
    legacy.name = "legacy-container"
    legacy.id = "legacy-container-id"
    legacy.status = "exited"
    legacy.attrs = {
        "State": {"ExitCode": 0, "FinishedAt": datetime.datetime.now(datetime.UTC).isoformat()},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    legacy.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "legacy-job",
        JOB_STEP_NAME_LABEL: "legacy-step",
        JOB_TASK_ID_LABEL: "legacy-task",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }
    docker_client_mock.containers.list.return_value = [legacy]
    docker_job.check_step_is_terminal = MagicMock(return_value=True)

    docker_job.cleanup_steps()

    docker_job.check_step_is_terminal.assert_not_called()
    legacy.remove.assert_not_called()


def test_cleanup_job_persistent_storage_labels_cleanup_container_owner(docker_job, docker_client_mock):
    docker_job.cleanup_job_persistent_storage("default", "job-owner-test")

    cleanup_args = docker_client_mock.containers.create.call_args[1]
    assert cleanup_args["labels"][JOB_CONTROLLER_INSTANCE_ID_LABEL] == TEST_JOBS_CONTROLLER_INSTANCE_ID
    assert cleanup_args["labels"][JOB_TYPE_LABEL] == JOB_TYPE_STORAGE_CLEANUP


def _cleanup_container(docker_client_mock, exit_code: int = 0, wait_error: Exception | None = None) -> None:
    container = MagicMock()
    container.wait.return_value = {"StatusCode": exit_code}
    container.wait.side_effect = wait_error
    docker_client_mock.containers.create.side_effect = None
    docker_client_mock.containers.create.return_value = container


def test_reclaim_reports_storage_removed_by_the_cleanup_container(docker_job, docker_client_mock):
    _cleanup_container(docker_client_mock)

    assert docker_job.reclaim_persistent_storage("default", "job-1", job_id="platform-job-owner") is True


@pytest.mark.parametrize("failure", ["exit", "create", "wait"])
def test_reclaim_raises_when_the_cleanup_container_fails(docker_job, docker_client_mock, failure):
    """The reconciler keeps the reclaim record on a raise, and retries on a later tick."""
    _cleanup_container(
        docker_client_mock,
        exit_code=1 if failure == "exit" else 0,
        wait_error=APIError("daemon unavailable") if failure == "wait" else None,
    )
    if failure == "create":
        docker_client_mock.containers.create.side_effect = APIError("daemon unavailable")

    with pytest.raises(JobStorageError):
        docker_job.reclaim_persistent_storage("default", "job-1", job_id="platform-job-owner")


def test_created_step_does_not_ttl_before_backend_acceptance(docker_job, docker_client_mock, test_job_step):
    """CREATED age should not fail a step before the backend accepts it."""
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_before_active
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_job_step.created_at = old_timestamp
    test_job_step.updated_at = old_timestamp
    test_job_step.status = HelixJobStatus.CREATED
    executor_config = test_job_step.step_spec.executor
    docker_job._container_run_threadpool = MagicMock()

    try:
        result = docker_job.schedule_single_container(executor_config, test_job_step)
    finally:
        if docker_job._container_run_threadpool.submit.called:
            docker_job._container_start_admission.release()

    assert result.status == HelixJobStatus.PENDING
    docker_job._container_run_threadpool.submit.assert_called_once()


def test_docker_schedule_defers_when_start_admission_full(docker_job, docker_client_mock, test_job_step):
    """A full Docker start gate leaves the step CREATED and avoids per-attempt Docker setup."""
    acquired = 0
    try:
        for _ in range(DOCKER_CONTAINER_START_WORKERS):
            assert docker_job._container_start_admission.acquire(blocking=False)
            acquired += 1

        with pytest.raises(SchedulingDeferred, match="Docker start worker capacity is full"):
            docker_job.schedule_single_container(test_job_step.step_spec.executor, test_job_step)

        docker_client_mock.containers.create.assert_not_called()
        docker_client_mock.containers.run.assert_not_called()
    finally:
        for _ in range(acquired):
            docker_job._container_start_admission.release()


def test_failed_schedule_logs_status_update_failure_and_releases_admission(docker_job, test_job_step):
    assert docker_job._container_start_admission.acquire(blocking=False)
    docker_job._run_container_in_thread = MagicMock(
        side_effect=FailedToScheduleError("container failed", error_details={"message": "container failed"})
    )
    docker_job._jobs.update_job_step_status.side_effect = RuntimeError("jobs service unavailable")

    with patch("nhx.core.jobs.controllers.backends.docker.logger.exception") as log_exception:
        docker_job.run_container(test_job_step, {})

    log_exception.assert_any_call("Failed to schedule container for job step")
    log_exception.assert_any_call("Failed to persist scheduling error for job step")
    docker_job._jobs.update_job_step_status.assert_called_once()
    assert docker_job._container_start_admission.acquire(blocking=False)
    docker_job._container_start_admission.release()


def test_failed_schedule_revokes_prepared_workload_delegation(docker_job, test_job_step):
    assert docker_job._container_start_admission.acquire(blocking=False)
    docker_job._run_container_in_thread = MagicMock(
        side_effect=FailedToScheduleError("container failed", error_details={"message": "container failed"})
    )
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    docker_job.run_container(
        test_job_step,
        {"_nhx_workload_delegation_id": "job:prepared-delegation"},
    )

    workload_delegation_store.revoke_by_id.assert_called_once_with("job:prepared-delegation")
    assert docker_job._container_start_admission.acquire(blocking=False)
    docker_job._container_start_admission.release()


def test_terminal_step_update_revokes_workload_delegation(docker_job, test_job_step_with_auth_context):
    container = MagicMock()
    container.name = "job-test-job-id-test-step"
    container.labels = {
        JOB_TASK_ID_LABEL: "task-success",
        DOCKER_WORKLOAD_DELEGATION_ID_LABEL: "workload-delegation-test",
    }
    docker_job.map_docker_container_status_to_platform_status = MagicMock(
        return_value=(HelixJobStatus.COMPLETED, {}, "")
    )
    docker_job.docker_state_debug_fields = MagicMock(return_value={})
    expected_delegation_id = "workload-delegation-test"
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    with patch("nhx.common.config.get_auth_config", return_value=workload_token_exchange_auth_config()):
        update = docker_job.create_step_update(test_job_step_with_auth_context, container)

    assert update.status == HelixJobStatus.COMPLETED
    workload_delegation_store.revoke_for_docker_container.assert_called_once_with(expected_delegation_id, container.id)
    docker_job._jobs.update_attempt_step_task.assert_called_once()


def test_resuming_step_skips_before_active_ttl_enforcement(docker_job, test_job_step):
    """RESUMING must not apply ttl_seconds_before_active (pause/resume rebasing)."""
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_before_active
    old_created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_job_step.created_at = old_created
    test_job_step.updated_at = datetime.datetime.now(datetime.timezone.utc)
    test_job_step.status = HelixJobStatus.RESUMING
    assert docker_job.should_enforce_before_active_ttl(test_job_step) is False


def test_before_active_ttl_uses_latest_of_created_and_updated(docker_job, test_job_step):
    """After resume, updated_at rebases the pending TTL so old created_at alone does not expire."""
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_before_active
    old_created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_job_step.created_at = old_created
    test_job_step.updated_at = datetime.datetime.now(datetime.timezone.utc)
    test_job_step.status = HelixJobStatus.PENDING
    assert docker_job.check_step_ttl_before_active(test_job_step, ttl_seconds) is False


def test_cleanup_pending_created_container_by_ttl(docker_job, docker_client_mock, mock_jobs_client, test_job_step):
    """A stale PENDING step with a Docker-created container transitions to ERROR."""
    # Get the TTL configuration (default is 30 minutes)
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_before_active

    # Set the step to PENDING status
    test_job_step.status = HelixJobStatus.PENDING

    # Create a step with an created_at timestamp that exceeds the TTL (35 minutes ago)
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_job_step.created_at = old_timestamp
    test_job_step.updated_at = old_timestamp

    # Create a mock container that the sync method will find (with owner labels so we kill it)
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.status = "created"
    task_id = uuid.uuid4().hex
    container_mock.labels = {
        JOB_ID_LABEL: test_job_step.job,
        JOB_STEP_NAME_LABEL: test_job_step.name,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }

    # Mock containers.get to return our container
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    # Call sync which should detect the TTL timeout
    result = docker_job.sync(test_job_step)

    # Verify that it returns an ERROR status with timeout message
    assert result.status == HelixJobStatus.ERROR.value
    assert result.status_details == {"message": "Job timed out after reaching max TTL of 1800 seconds"}
    assert result.error_details == {"message": "Job timed out after reaching max TTL of 1800 seconds"}

    # Verify that the container was killed
    container_mock.kill.assert_called_once()

    # Verify that the task was updated via the API
    mock_jobs_client.update_attempt_step_task.assert_called_once()
    task_call = mock_jobs_client.update_attempt_step_task.call_args
    assert task_call.kwargs["name"] == task_id
    assert task_call.kwargs["workspace"] == test_job_step.workspace
    assert task_call.kwargs["job"] == test_job_step.job
    assert task_call.kwargs["step"] == test_job_step.name
    assert task_call.kwargs["body"].status == HelixJobStatus.ERROR
    assert task_call.kwargs["body"].status_details == {
        "message": "Job timed out after reaching max TTL of 1800 seconds"
    }
    assert task_call.kwargs["body"].error_details == {"message": "Job timed out after reaching max TTL of 1800 seconds"}


def test_pending_running_container_preempts_before_active_ttl(docker_job, docker_client_mock, test_job_step):
    """If Docker is running, reconcile PENDING to ACTIVE instead of timing out first."""
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_before_active
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_job_step.status = HelixJobStatus.PENDING
    test_job_step.created_at = old_timestamp
    test_job_step.updated_at = old_timestamp

    task_id = uuid.uuid4().hex
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.name = "job-test-job-id-test-step"
    container_mock.status = "running"
    container_mock.labels = {
        JOB_ID_LABEL: test_job_step.job,
        JOB_STEP_NAME_LABEL: test_job_step.name,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }
    container_mock.attrs = {"State": {"Status": "running", "Running": True}, "HostConfig": {}}
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    result = docker_job.sync(test_job_step)

    assert result.status == HelixJobStatus.ACTIVE.value
    assert result.status_details == {"message": "Job is running"}
    container_mock.kill.assert_not_called()


def test_pending_exited_container_preempts_before_active_ttl(docker_job, docker_client_mock, test_job_step):
    """If Docker already exited successfully, reconcile PENDING to COMPLETED instead of timing out first."""
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_before_active
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_job_step.status = HelixJobStatus.PENDING
    test_job_step.created_at = old_timestamp
    test_job_step.updated_at = old_timestamp

    task_id = uuid.uuid4().hex
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.name = "job-test-job-id-test-step"
    container_mock.status = "exited"
    container_mock.labels = {
        JOB_ID_LABEL: test_job_step.job,
        JOB_STEP_NAME_LABEL: test_job_step.name,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }
    container_mock.attrs = {"State": {"Status": "exited", "ExitCode": 0}, "HostConfig": {}}
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    result = docker_job.sync(test_job_step)

    assert result.status == HelixJobStatus.COMPLETED.value
    assert result.status_details == {"message": "Job completed successfully with exit code 0"}
    container_mock.kill.assert_not_called()


def test_cleanup_active_by_ttl(docker_job, docker_client_mock, mock_jobs_client, test_job_step):
    """Test that sync of an ACTIVE step transitions to an ERROR state when step's created_at exceeds TTL."""
    # Get the TTL configuration for active jobs (default is 24 hours)
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_active

    # Set the step to ACTIVE status
    test_job_step.status = HelixJobStatus.ACTIVE

    # Create a step with an created_at timestamp that exceeds the TTL (25 hours ago)
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 3600)
    test_job_step.created_at = old_timestamp

    # Create a mock container that the sync method will find (with owner labels so we kill it)
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.status = "running"
    task_id = uuid.uuid4().hex
    container_mock.labels = {
        JOB_ID_LABEL: test_job_step.job,
        JOB_STEP_NAME_LABEL: test_job_step.name,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }

    # Mock containers.get to return our container
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    # Call sync which should detect the TTL timeout
    result = docker_job.sync(test_job_step)

    # Verify that it returns an ERROR status with timeout message
    assert result.status == HelixJobStatus.ERROR.value
    assert result.status_details == {"message": "Job timed out after reaching max TTL of 86400 seconds"}
    assert result.error_details == {"message": "Job timed out after reaching max TTL of 86400 seconds"}

    # Verify that the container was killed
    container_mock.kill.assert_called_once()

    # Verify that the task was updated via the API
    mock_jobs_client.update_attempt_step_task.assert_called_once()
    task_call = mock_jobs_client.update_attempt_step_task.call_args
    assert task_call.kwargs["name"] == task_id
    assert task_call.kwargs["workspace"] == test_job_step.workspace
    assert task_call.kwargs["job"] == test_job_step.job
    assert task_call.kwargs["step"] == test_job_step.name
    assert task_call.kwargs["body"].status == HelixJobStatus.ERROR
    assert task_call.kwargs["body"].status_details == {
        "message": "Job timed out after reaching max TTL of 86400 seconds"
    }
    assert task_call.kwargs["body"].error_details == {
        "message": "Job timed out after reaching max TTL of 86400 seconds"
    }


def test_ttl_enforcement_handles_409_when_kill_races_with_stopped_container(
    docker_job, docker_client_mock, mock_jobs_client, test_job_step
):
    """Test TTL enforcement handles gracefully when container.kill() races with a stopped container."""
    # Get the TTL configuration for pending/created jobs
    ttl_seconds = docker_job._execution_profile_config.ttl_seconds_before_active

    # Set the step to PENDING status
    test_job_step.status = HelixJobStatus.PENDING

    # Create a step with an created_at timestamp that exceeds the TTL
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_job_step.created_at = old_timestamp
    test_job_step.updated_at = old_timestamp

    # Create a mock container
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.name = "job-test-job-id-test-step"
    container_mock.status = "created"
    task_id = uuid.uuid4().hex
    container_mock.labels = {
        JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
        JOB_ID_LABEL: test_job_step.job,
        JOB_STEP_NAME_LABEL: test_job_step.name,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }

    # Mock container.kill() to raise APIError with 409 status (container already stopped)
    api_error = APIError("Container already stopped", response=MagicMock(status_code=409))
    container_mock.kill.side_effect = api_error

    # Mock containers.get to return our container
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    # Call sync which should detect the TTL timeout and attempt to kill the container
    result = docker_job.sync(test_job_step)

    # Verify that it returns an ERROR status with timeout message
    assert result.status == HelixJobStatus.ERROR.value
    assert result.status_details == {"message": "Job timed out after reaching max TTL of 1800 seconds"}
    assert result.error_details == {"message": "Job timed out after reaching max TTL of 1800 seconds"}

    # Verify that container.kill() was called (even though it raised 409)
    container_mock.kill.assert_called_once()

    # Verify that the task was updated via the API despite the 409 error
    mock_jobs_client.update_attempt_step_task.assert_called_once()
    task_call = mock_jobs_client.update_attempt_step_task.call_args
    assert task_call.kwargs["name"] == task_id
    assert task_call.kwargs["workspace"] == test_job_step.workspace
    assert task_call.kwargs["job"] == test_job_step.job
    assert task_call.kwargs["step"] == test_job_step.name
    assert task_call.kwargs["body"].status == HelixJobStatus.ERROR
    assert task_call.kwargs["body"].status_details == {
        "message": "Job timed out after reaching max TTL of 1800 seconds"
    }
    assert task_call.kwargs["body"].error_details == {"message": "Job timed out after reaching max TTL of 1800 seconds"}


@pytest.mark.parametrize(
    "stopped", [HelixJobStatus.CANCELLED, HelixJobStatus.PAUSED, HelixJobStatus.ERROR, HelixJobStatus.COMPLETED]
)
def test_placement_stop_is_retried_by_cleanup(docker_job, docker_client_mock, mock_jobs_client, test_job_step, stopped):
    placement = JobUpdate(status=HelixJobStatus.PENDING, placement_task_id="task-original")
    stored_step = test_job_step.model_copy(update={"status": stopped})
    mock_jobs_client.get_attempt_step.return_value.data.return_value = stored_step
    container = MagicMock(id="running-container-id", status="running")
    container.labels = owned_container_labels(
        {
            JOB_TYPE_LABEL: JOB_TYPE_JOB,
            JOB_ID_LABEL: test_job_step.job,
            JOB_STEP_NAME_LABEL: test_job_step.name,
            JOB_WORKSPACE_ID_LABEL: test_job_step.workspace,
            JOB_ATTEMPT_ID_LABEL: test_job_step.attempt_id,
            JOB_STEP_ID_LABEL: test_job_step.id,
            JOB_TASK_ID_LABEL: placement.placement_task_id,
        }
    )
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container
    docker_client_mock.containers.list.return_value = [container]
    unavailable = APIError("daemon unavailable", response=MagicMock(status_code=503))
    container.stop.side_effect = [unavailable, unavailable, None]

    # A transient stop failure must not escape into the scheduler's ERROR-write path.
    docker_job.stop_after_placement_conflict(test_job_step, placement)
    docker_job.cleanup_steps()
    docker_job.cleanup_steps()
    assert container.stop.call_count == 3
    docker_client_mock.containers.list.return_value = []
    docker_job.cleanup_steps()
    assert container.stop.call_count == 3
    assert mock_jobs_client.get_attempt_step.call_count == 2
    mock_jobs_client.update_job_step_status.assert_not_called()
    assert stored_step.status == stopped

    # The same step UUID may be resumed. A new live container with the same
    # name and labels must not inherit an outstanding stop for its predecessor.
    mock_jobs_client.get_attempt_step.return_value.data.return_value = stored_step.model_copy(
        update={"status": HelixJobStatus.ACTIVE}
    )
    replacement = MagicMock(id="replacement-id", status="running", labels=container.labels)
    replacement.name = container.name
    docker_client_mock.containers.list.return_value = [replacement]
    docker_job.cleanup_steps()
    replacement.stop.assert_not_called()


@pytest.mark.parametrize("container_resume", [None, "2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"])
def test_resume_does_not_adopt_previous_live_container(docker_job, docker_client_mock, test_job_step, container_resume):
    resumed_at = "2026-01-02T00:00:00+00:00"
    step = test_job_step.model_copy(
        update={"status": HelixJobStatus.RESUMING, "status_details": {RESUMED_AT: resumed_at}}
    )
    container = MagicMock(status="running", labels=owned_container_labels(step_identity_labels(step)))
    if container_resume:
        container.labels[DOCKER_RESUMED_AT_LABEL] = container_resume
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container

    docker_job._remove_stopped_container_before_scheduling(step)

    if container_resume == resumed_at:
        container.remove.assert_not_called()
    else:
        container.remove.assert_called_once_with(force=True)


@pytest.mark.parametrize(
    "step_id,task_id",
    [("other-workspace-step", "other-task"), ("test-step-id", "resumed-task"), ("test-step-id", None)],
)
def test_conflicting_placement_does_not_stop_same_name_container(
    docker_job, docker_client_mock, test_job_step, step_id, task_id
):
    container = MagicMock(
        labels=owned_container_labels(
            {**step_identity_labels(test_job_step), JOB_STEP_ID_LABEL: step_id, JOB_TASK_ID_LABEL: task_id}
        )
    )
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container

    docker_job.stop_after_placement_conflict(
        test_job_step, JobUpdate(status=HelixJobStatus.PENDING, placement_task_id="original-task")
    )

    container.stop.assert_not_called()


def test_sync_stop_container_already_stopped(docker_job, docker_client_mock, mock_jobs_client, test_job_step):
    """Test that sync handles gracefully when container.stop() is called on already stopped container."""
    # Set the step to CANCELLING status (which triggers sync_stop_container)
    test_job_step.status = HelixJobStatus.CANCELLING

    # Create a mock container that's already stopped (with owner labels so we attempt stop)
    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.name = "job-test-job-id-test-step"
    container_mock.status = "exited"
    container_mock.attrs = {"State": {"ExitCode": 0}}
    task_id = uuid.uuid4().hex
    container_mock.labels = {
        JOB_ID_LABEL: test_job_step.job,
        JOB_STEP_NAME_LABEL: test_job_step.name,
        JOB_TASK_ID_LABEL: task_id,
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }

    container_mock.labels.update(step_identity_labels(test_job_step))
    # Mock container.stop() to raise APIError with 409 status (container already stopped)
    api_error = APIError("Container already stopped", response=MagicMock(status_code=409))
    container_mock.stop.side_effect = api_error

    # Mock containers.get to return our container
    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    # Call sync which should attempt to stop the container
    result = docker_job.sync(test_job_step)

    # Verify that container.stop() was called (even though it raised 409)
    container_mock.stop.assert_called_once()

    # Verify that the sync still completes successfully and returns the appropriate status
    # Since the container is exited with code 0 and step is CANCELLING, it should be CANCELLED
    assert result.status == HelixJobStatus.CANCELLED.value
    assert "Job was cancelled successfully" in result.status_details["message"]
    assert result.error_details == {}

    # Verify that the task was updated via the API
    mock_jobs_client.update_attempt_step_task.assert_called_once()
    task_call = mock_jobs_client.update_attempt_step_task.call_args
    assert task_call.kwargs["name"] == task_id
    assert task_call.kwargs["workspace"] == test_job_step.workspace
    assert task_call.kwargs["job"] == test_job_step.job
    assert task_call.kwargs["step"] == test_job_step.name
    assert task_call.kwargs["body"].status == HelixJobStatus.CANCELLED
    assert task_call.kwargs["body"].status_details == {"message": "Job was cancelled successfully with exit code 0"}
    assert task_call.kwargs["body"].error_details == {}
    assert task_call.kwargs["body"].error_stack == ""


def test_sync_stop_container_skips_when_not_owned_by_jobs_controller(docker_job, docker_client_mock, test_job_step):
    """sync_stop_container must not call container.stop() if the container is not owned by this controller."""
    test_job_step.status = HelixJobStatus.CANCELLING

    container_mock = MagicMock()
    container_mock.id = "16-character-uid"
    container_mock.name = "job-test-job-id-test-step"
    container_mock.status = "running"
    container_mock.labels = {}  # No JOB_MANAGED_BY_LABEL

    docker_client_mock.containers.get.side_effect = None
    docker_client_mock.containers.get.return_value = container_mock

    result = docker_job.sync(test_job_step)

    container_mock.stop.assert_not_called()
    assert result.status == HelixJobStatus.ERROR.value
    assert "not owned" in result.error_details.get("message", "")


# ============================================================================
# Auth Context Propagation Tests
# ============================================================================


@pytest.fixture
def test_job_step_with_auth_context():
    """Create a test job step with auth context for testing."""
    return HelixJobStepWithContext(
        id="test-step-id",
        job="job-test-job-id",
        job_id="job-id-1234",
        attempt_id="test-job-attempt-id",
        fileset="test-logs-fileset",
        workspace="default",
        name="test-step",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="test-image"),
            ),
            config={"test_param": "value"},
        ),
        status=HelixJobStatus.PENDING,
        auth_context=AuthContext(
            principal_id="creator@example.com",
            principal_email="creator@example.com",
            principal_groups=["engineering", "ml-team"],
        ),
    )


def test_docker_job_schedule_with_auth_context(docker_job, docker_client_mock, test_job_step_with_auth_context):
    """Test that scheduling sets NHX_PRINCIPAL and launcher OTLP headers when auth_context is present.

    Verifies GitLab issue #3390 Gap 2: job tasks should run with the creating
    user's auth context, propagated via the NHX_PRINCIPAL environment variable
    and private launcher OTLP headers for authenticated telemetry export.
    """
    step_spec = test_job_step_with_auth_context.step_spec
    executor_config = step_spec.executor

    docker_job.schedule(executor_config, test_job_step_with_auth_context)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Get the job container call arguments (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    kwargs = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    # Verify NHX_PRINCIPAL env var is set
    env = kwargs["environment"]
    assert NHX_PRINCIPAL_ENVVAR in env

    # Verify JSON structure uses Principal field names (id, email, groups)
    principal_json = env[NHX_PRINCIPAL_ENVVAR]
    principal_data = json.loads(principal_json)

    assert principal_data == {
        "id": "creator@example.com",
        "email": "creator@example.com",
        "groups": ["engineering", "ml-team"],
        "authz_aliases": [],
        "on_behalf_of_authz_aliases": [],
    }

    # Verify launcher application log auth is not configured through env headers.
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_HEADERS" not in env
    assert "NHX_JOB_LAUNCHER_LOGS_EXPORTER" not in env
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_PROTOCOL" not in env

    # Verify no globally scoped OTEL header environment variables are set
    assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in env
    assert env["OTEL_LOGS_EXPORTER"] == "none"
    assert "OTEL_SERVICE_NAME" not in env
    assert "OTEL_EXPORTER_OTLP_LOGS_HEADERS" not in env


def test_docker_job_schedule_without_auth_context(docker_job, docker_client_mock, test_job_step):
    """Test that auth env vars are NOT set when auth_context is absent."""
    step_spec = test_job_step.step_spec
    executor_config = step_spec.executor

    docker_job.schedule(executor_config, test_job_step)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Get the job container call arguments (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    kwargs = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    # Verify auth env vars are NOT set
    env = kwargs["environment"]
    assert NHX_PRINCIPAL_ENVVAR not in env
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_HEADERS" not in env
    assert "NHX_JOB_LAUNCHER_LOGS_EXPORTER" not in env
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_PROTOCOL" not in env


def test_docker_job_schedule_with_auth_context_empty_groups():
    """Test that empty groups list is serialized correctly in auth context."""
    auth_context = AuthContext(
        principal_id="user@example.com",
        principal_email="user@example.com",
        principal_groups=[],
    )

    # Verify groups is serialized as empty list, not omitted
    principal = Principal(
        id=auth_context.principal_id,
        email=auth_context.principal_email,
        groups=auth_context.principal_groups or [],
    )
    principal_json = principal.model_dump_json()
    principal_data = json.loads(principal_json)

    assert "groups" in principal_data
    assert principal_data["groups"] == []


def test_docker_job_schedule_with_auth_context_no_email():
    """Test that auth context without email is serialized correctly."""
    auth_context = AuthContext(
        principal_id="service-account",
        principal_email=None,
        principal_groups=["service-accounts"],
    )

    principal = Principal(
        id=auth_context.principal_id,
        email=auth_context.principal_email,
        groups=auth_context.principal_groups or [],
    )
    principal_json = principal.model_dump_json()
    principal_data = json.loads(principal_json)

    assert principal_data["id"] == "service-account"
    assert principal_data.get("email") is None
    assert principal_data["groups"] == ["service-accounts"]


def test_docker_job_schedule_with_job_step_auth_context_none_groups(
    docker_job, docker_client_mock, test_job_step_with_auth_context
):
    """Test that a job step auth context with principal_groups=None is handled correctly."""

    test_job_step_with_auth_context.auth_context = JobStepAuthContext.model_construct(
        principal_id="user@example.com",
        principal_email="user@example.com",
        principal_groups=None,
    )

    # This should not raise a validation error - exercises the actual code path
    docker_job.schedule(test_job_step_with_auth_context.step_spec.executor, test_job_step_with_auth_context)

    # Wait for background thread to complete
    docker_job._container_run_threadpool.shutdown(wait=True)
    docker_job._container_run_threadpool = MagicMock()  # Reset for cleanup

    # Get the job container call arguments (create call)
    create_call_args = docker_client_mock.containers.create.call_args
    kwargs = create_call_args[1] if create_call_args[1] else create_call_args[0][0]

    # Verify NHX_PRINCIPAL env var is set correctly
    env = kwargs["environment"]
    assert NHX_PRINCIPAL_ENVVAR in env

    # Verify JSON structure - groups should be empty list (default) not None
    principal_json = env[NHX_PRINCIPAL_ENVVAR]
    principal_data = json.loads(principal_json)

    assert principal_data["id"] == "user@example.com"
    assert principal_data["email"] == "user@example.com"
    assert principal_data["groups"] == []  # Default factory kicks in, not None


def test_cleanup_single_container_checks_storage_cleanup_allowed(docker_job, docker_client_mock):
    """Test that cleanup_single_container only cleans up persistent storage when cleanup is allowed."""
    # Create a mock container with persistent storage label that exited successfully
    mock_container = MagicMock()
    mock_container.name = "test-container-success"
    mock_container.id = "success-container-id"
    mock_container.attrs = {
        "State": {"ExitCode": 0},
    }
    mock_container.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
        JOB_TASK_ID_LABEL: "task-success",
        JOB_USES_PERSISTENT_STORAGE_LABEL: "true",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }

    # Mock volume operations
    mock_volume = MagicMock()
    docker_client_mock.volumes.get.return_value = mock_volume

    # Test Case 1: cleanup is NOT allowed - should skip persistent storage cleanup
    docker_job.check_job_persistent_storage_cleanup_allowed = MagicMock(return_value=False)
    docker_job.cleanup_job_persistent_storage = MagicMock()

    docker_job.cleanup_single_container(mock_container)

    # Verify container and task volumes were cleaned up
    assert mock_container.remove.call_count == 1
    assert docker_client_mock.volumes.get.call_count == 3  # task storage + config + workload identity volumes

    # Verify persistent storage cleanup was NOT called
    docker_job.cleanup_job_persistent_storage.assert_not_called()

    # Verify persistent storage cleanup eligibility was checked
    docker_job.check_job_persistent_storage_cleanup_allowed.assert_called_once_with(
        job="test-job-id", step_name="test-step", workspace="default", attempt_id=None
    )

    # Reset mocks
    mock_container.remove.reset_mock()
    docker_client_mock.volumes.get.reset_mock()
    docker_job.cleanup_job_persistent_storage.reset_mock()
    docker_job.check_job_persistent_storage_cleanup_allowed.reset_mock()

    # Test Case 2: cleanup is allowed - should proceed with persistent storage cleanup
    docker_job.check_job_persistent_storage_cleanup_allowed = MagicMock(return_value=True)

    docker_job.cleanup_single_container(mock_container)

    # Verify container and task volumes were cleaned up
    assert mock_container.remove.call_count == 1
    assert docker_client_mock.volumes.get.call_count == 3  # task storage + config + workload identity volumes

    # Verify persistent storage cleanup WAS called
    docker_job.cleanup_job_persistent_storage.assert_called_once_with("default", "test-job-id")

    # Verify persistent storage cleanup eligibility was checked
    docker_job.check_job_persistent_storage_cleanup_allowed.assert_called_once_with(
        job="test-job-id", step_name="test-step", workspace="default", attempt_id=None
    )


def test_persistent_storage_cleanup_rejects_non_final_step_when_job_is_terminal(docker_job):
    """Keep shared job storage when a completed container belongs to an intermediate step."""
    docker_job._jobs.get_job.return_value = data_response(
        SimpleNamespace(
            status=HelixJobStatus.COMPLETED,
            platform_spec=SimpleNamespace(
                steps=[
                    SimpleNamespace(name="download"),
                    SimpleNamespace(name="training"),
                ]
            ),
        )
    )
    docker_job._jobs.get_job_step.return_value = data_response(
        SimpleNamespace(name="download-1", config={STEP_SPEC_NAME_CONFIG_KEY: "download"})
    )

    assert (
        docker_job.check_job_persistent_storage_cleanup_allowed(
            job="customizer-job", step_name="download-1", workspace="default"
        )
        is False
    )


def test_persistent_storage_cleanup_allows_final_step_when_job_is_terminal(docker_job):
    docker_job._jobs.get_job.return_value = data_response(
        SimpleNamespace(
            status=HelixJobStatus.COMPLETED,
            platform_spec=SimpleNamespace(
                steps=[
                    SimpleNamespace(name="download"),
                    SimpleNamespace(name="training"),
                ]
            ),
        )
    )
    docker_job._jobs.get_job_step.return_value = data_response(
        SimpleNamespace(name="training-1", config={STEP_SPEC_NAME_CONFIG_KEY: "training"})
    )

    assert docker_job.check_job_persistent_storage_cleanup_allowed(
        job="customizer-job", step_name="training-1", workspace="default"
    )


def test_persistent_storage_cleanup_rejects_old_attempt_while_current_job_is_active(docker_job):
    docker_job._jobs.get_job.return_value = data_response(
        SimpleNamespace(
            status=HelixJobStatus.ACTIVE,
            platform_spec=SimpleNamespace(steps=[SimpleNamespace(name="new-final-step")]),
        )
    )
    docker_job._jobs.get_job_attempt.return_value = data_response(
        SimpleNamespace(
            status=HelixJobStatus.COMPLETED,
            platform_spec=SimpleNamespace(steps=[SimpleNamespace(name="attempt-final-step")]),
        )
    )
    docker_job._jobs.get_attempt_step.return_value = data_response(
        SimpleNamespace(name="attempt-final-step-1", config={STEP_SPEC_NAME_CONFIG_KEY: "attempt-final-step"})
    )

    assert not docker_job.check_job_persistent_storage_cleanup_allowed(
        job="customizer-job", step_name="attempt-final-step-1", workspace="default", attempt_id="attempt-1"
    )
    docker_job._jobs.get_job_attempt.assert_not_called()


def test_persistent_storage_cleanup_uses_attempt_snapshot(docker_job):
    docker_job._jobs.get_job.return_value = data_response(
        SimpleNamespace(
            status=HelixJobStatus.COMPLETED,
            platform_spec=SimpleNamespace(steps=[SimpleNamespace(name="new-final-step")]),
        )
    )
    docker_job._jobs.get_job_attempt.return_value = data_response(
        SimpleNamespace(
            status=HelixJobStatus.COMPLETED,
            platform_spec=SimpleNamespace(steps=[SimpleNamespace(name="attempt-final-step")]),
        )
    )
    docker_job._jobs.get_attempt_step.return_value = data_response(
        SimpleNamespace(name="attempt-final-step-1", config={STEP_SPEC_NAME_CONFIG_KEY: "attempt-final-step"})
    )

    assert docker_job.check_job_persistent_storage_cleanup_allowed(
        job="customizer-job", step_name="attempt-final-step-1", workspace="default", attempt_id="attempt-1"
    )
    docker_job._jobs.get_job_attempt.assert_called_once_with(
        job="customizer-job",
        attempt="attempt-1",
        workspace="default",
    )


def test_cleanup_single_container_without_persistent_storage_label(docker_job, docker_client_mock):
    """Test that cleanup_single_container doesn't check job terminal state when container doesn't use persistent storage."""
    # Create a mock container WITHOUT persistent storage label
    mock_container = MagicMock()
    mock_container.name = "test-container-no-storage"
    mock_container.id = "no-storage-container-id"
    mock_container.attrs = {
        "State": {"ExitCode": 0},
    }
    mock_container.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_TASK_ID_LABEL: "task-no-storage",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        # No JOB_USES_PERSISTENT_STORAGE_LABEL
    }

    # Mock volume operations
    mock_volume = MagicMock()
    docker_client_mock.volumes.get.return_value = mock_volume

    docker_job.check_job_persistent_storage_cleanup_allowed = MagicMock()
    docker_job.cleanup_job_persistent_storage = MagicMock()

    docker_job.cleanup_single_container(mock_container)

    # Verify container and task volumes were cleaned up
    assert mock_container.remove.call_count == 1
    assert docker_client_mock.volumes.get.call_count == 3  # task storage + config + workload identity volumes

    # Verify persistent storage cleanup eligibility was NOT checked (no persistent storage to cleanup)
    docker_job.check_job_persistent_storage_cleanup_allowed.assert_not_called()

    # Verify persistent storage cleanup was NOT called
    docker_job.cleanup_job_persistent_storage.assert_not_called()


def test_cleanup_single_container_revokes_workload_delegation_from_labels(docker_job, docker_client_mock):
    mock_container = MagicMock()
    mock_container.name = "test-container-workload-identity"
    mock_container.id = "workload-identity-container-id"
    mock_container.attrs = {
        "State": {"ExitCode": 0},
    }
    mock_container.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_ATTEMPT_ID_LABEL: "test-attempt-id",
        JOB_STEP_ID_LABEL: "test-step-id",
        JOB_STEP_NAME_LABEL: "test-step",
        JOB_TASK_ID_LABEL: "task-success",
        DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL: WORKLOAD_IDENTITY_TOKEN_FILE_PATH,
        DOCKER_WORKLOAD_DELEGATION_ID_LABEL: "workload-delegation-test",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }
    mock_volume = MagicMock()
    docker_client_mock.volumes.get.return_value = mock_volume
    expected_delegation_id = "workload-delegation-test"
    workload_delegation_store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = workload_delegation_store

    docker_job.cleanup_single_container(mock_container)

    workload_delegation_store.revoke_for_docker_container.assert_called_once_with(
        expected_delegation_id, mock_container.id
    )
    assert mock_container.remove.call_count == 1
    assert docker_client_mock.volumes.get.call_count == 3


def test_cleanup_single_container_step_terminal_but_job_has_more_steps(docker_job, docker_client_mock):
    """Test that persistent storage is NOT cleaned up when a step is terminal but the job has more steps to run.

    This simulates a multi-step job where step 1 completes successfully but step 2 still needs to run.
    The step is in terminal state, but the job is not terminal yet, so persistent storage should be preserved.
    """
    # Create a mock container for step 1 that completed successfully with persistent storage
    mock_container = MagicMock()
    mock_container.name = "test-job-step1"
    mock_container.id = "step1-container-id"
    mock_container.attrs = {
        "State": {"ExitCode": 0},
    }
    mock_container.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "multi-step-job",
        JOB_STEP_NAME_LABEL: "step1",
        JOB_TASK_ID_LABEL: "task-step1",
        JOB_USES_PERSISTENT_STORAGE_LABEL: "true",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
    }

    # Mock volume operations
    mock_volume = MagicMock()
    docker_client_mock.volumes.get.return_value = mock_volume

    # Mock check_step_is_terminal to return True (step 1 is complete)
    docker_job.check_step_is_terminal = MagicMock(return_value=True)

    # Mock persistent storage cleanup eligibility to return False (step 2 still needs to run)
    docker_job.check_job_persistent_storage_cleanup_allowed = MagicMock(return_value=False)

    docker_job.cleanup_job_persistent_storage = MagicMock()

    # Call cleanup on the step 1 container
    docker_job.cleanup_single_container(mock_container)

    # Verify container and task volumes were cleaned up
    assert mock_container.remove.call_count == 1
    assert docker_client_mock.volumes.get.call_count == 3  # task storage + config + workload identity volumes

    # Verify persistent storage cleanup eligibility was checked
    docker_job.check_job_persistent_storage_cleanup_allowed.assert_called_once_with(
        job="multi-step-job", step_name="step1", workspace="default", attempt_id=None
    )

    # Verify persistent storage cleanup was NOT called (job is not terminal yet)
    docker_job.cleanup_job_persistent_storage.assert_not_called()


def test_cleanup_steps_with_multi_step_job_only_first_step_complete(docker_job, docker_client_mock):
    """Test cleanup_steps with a multi-step job where only the first step is complete.

    Simulates a job with 2 steps where:
    - Step 1 container has exited successfully (terminal)
    - Step 2 container is still running (non-terminal)
    - The job itself is not terminal (active)

    Persistent storage should NOT be cleaned up.
    """
    docker_job._execution_profile_config.cleanup_completed_jobs_immediately = True

    # Use a recent timestamp so TTL-based cleanup doesn't trigger
    recent_time = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=5)).isoformat()

    # Mock check_step_is_terminal to return True for step1 (terminal)
    # and False for step2 (non-terminal)
    def check_step_side_effect(job, step_name, workspace, attempt_id=None):
        if step_name == "step1":
            return True
        return False

    docker_job.check_step_is_terminal = MagicMock(side_effect=check_step_side_effect)

    # Mock persistent storage cleanup eligibility to return False (job has more steps)
    docker_job.check_job_persistent_storage_cleanup_allowed = MagicMock(return_value=False)

    # Create mock container for step 1 that exited successfully
    mock_container_step1 = MagicMock()
    mock_container_step1.name = "multi-step-job-step1"
    mock_container_step1.id = "step1-container-id"
    mock_container_step1.status = "exited"
    mock_container_step1.attrs = {
        "State": {"ExitCode": 0, "FinishedAt": recent_time},
        "NetworkSettings": {"Networks": {"host": {}}},
    }
    mock_container_step1.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "multi-step-job",
        JOB_STEP_NAME_LABEL: "step1",
        JOB_TASK_ID_LABEL: "task-step1",
        JOB_USES_PERSISTENT_STORAGE_LABEL: "true",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Create mock container for step 2 that is still running
    mock_container_step2 = MagicMock()
    mock_container_step2.name = "multi-step-job-step2"
    mock_container_step2.id = "step2-container-id"
    mock_container_step2.status = "running"
    mock_container_step2.attrs = {"State": {"ExitCode": 0}}
    mock_container_step2.labels = {
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "multi-step-job",
        JOB_STEP_NAME_LABEL: "step2",
        JOB_TASK_ID_LABEL: "task-step2",
        JOB_USES_PERSISTENT_STORAGE_LABEL: "true",
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_CONTROLLER_INSTANCE_ID_LABEL: TEST_JOBS_CONTROLLER_INSTANCE_ID,
        JOB_TYPE_LABEL: JOB_TYPE_JOB,
    }

    # Mock containers.list to return both containers
    docker_client_mock.containers.list.return_value = [mock_container_step1, mock_container_step2]

    # Mock the network operations
    mock_network = MagicMock()
    docker_client_mock.networks.get.return_value = mock_network

    # Mock volume operations
    mock_volume = MagicMock()
    docker_client_mock.volumes.get.return_value = mock_volume

    # Mock cleanup_job_persistent_storage to track if it's called
    docker_job.cleanup_job_persistent_storage = MagicMock()

    # Run cleanup
    docker_job.cleanup_steps()

    # Verify step 1 container was cleaned up (it's terminal)
    assert mock_container_step1.remove.call_count == 1
    mock_container_step1.remove.assert_called_with(force=True)

    # Verify step 2 container was NOT cleaned up (it's still running)
    mock_container_step2.remove.assert_not_called()

    # Verify network cleanup happened for step 1
    mock_network.disconnect.assert_called_once_with(mock_container_step1)

    # Verify task storage volumes were cleaned up for step 1 (2 volumes per task)
    assert docker_client_mock.volumes.get.call_count == 3
    docker_client_mock.volumes.get.assert_any_call("task-storage-default-multi-step-job-task-step1")
    docker_client_mock.volumes.get.assert_any_call("task-config-default-multi-step-job-task-step1")
    docker_client_mock.volumes.get.assert_any_call("task-workload-identity-default-multi-step-job-task-step1")

    # Verify persistent storage cleanup eligibility was checked for step 1
    docker_job.check_job_persistent_storage_cleanup_allowed.assert_called_once_with(
        job="multi-step-job", step_name="step1", workspace="default", attempt_id=None
    )

    # Verify persistent storage cleanup was NOT called
    # because the job is not terminal yet (step 2 still running)
    docker_job.cleanup_job_persistent_storage.assert_not_called()


def test_terminal_container_without_delegation_id_does_not_revoke_by_reused_name(docker_job):
    container = MagicMock()
    container.labels = {
        JOB_TASK_ID_LABEL: "old-task",
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "same-job",
        JOB_ATTEMPT_ID_LABEL: "same-attempt",
        JOB_STEP_ID_LABEL: "same-step",
        DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL: WORKLOAD_IDENTITY_TOKEN_FILE_PATH,
    }
    store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = store
    with patch.object(docker_job, "_should_enable_workload_identity_for_step", return_value=True):
        docker_job._update_container_task(MagicMock(), container, HelixJobStatus.COMPLETED, {}, {}, "")
    store.revoke_by_id.assert_not_called()
    store.revoke_for_docker_container.assert_not_called()
    store.revoke.assert_not_called()


def test_delayed_container_cleanup_uses_its_saved_grant_after_controller_restart(docker_job):
    container = MagicMock()
    container.labels = {
        JOB_TASK_ID_LABEL: "old-task",
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "same-job",
        DOCKER_WORKLOAD_DELEGATION_ID_LABEL: "old-grant",
    }
    store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = store
    with (
        patch.object(docker_job, "cleanup_container"),
        patch.object(docker_job, "cleanup_task_storage_volumes"),
        patch.object(docker_job, "_is_container_owned_by_this_controller", return_value=False),
    ):
        docker_job.cleanup_single_container(container)
    store.revoke_for_docker_container.assert_called_once_with("old-grant", container.id)
    store.revoke.assert_not_called()


@pytest.mark.parametrize("bind_fails", [False, True])
def test_container_binding_must_succeed_before_start(docker_job, test_job_step, bind_fails: bool):
    store = workload_delegation_store_mock()
    docker_job._workload_delegation_store = store
    container = MagicMock(id="docker-assigned-id")
    events: list[str] = []

    def bind(delegation_id: str, container_id: str) -> None:
        assert (delegation_id, container_id) == ("grant", "docker-assigned-id")
        events.append("bind")
        if bind_fails:
            raise RuntimeError("persist failed")

    store.bind_docker_container.side_effect = bind
    container.start.side_effect = lambda: events.append("start")
    with (
        patch.object(docker_job, "cancel_scheduling", return_value=False),
        patch.object(docker_job, "get_container", return_value=None),
        patch.object(docker_job, "get_jobs_launcher_binary", return_value=io.BytesIO()),
        patch.object(docker_job, "_create_job_step_container", return_value=container),
    ):
        if bind_fails:
            with pytest.raises(
                FailedToScheduleError, match="Failed to persist Docker workload delegation binding"
            ) as failure:
                docker_job._run_container_in_thread(test_job_step, {"_nhx_workload_delegation_id": "grant"})
            assert isinstance(failure.value.__cause__, RuntimeError)
        else:
            docker_job._run_container_in_thread(test_job_step, {"_nhx_workload_delegation_id": "grant"})
    assert events == (["bind"] if bind_fails else ["bind", "start"])


def test_interrupted_setup_cannot_adopt_unbound_existing_container(docker_job, test_job_step):
    store = workload_delegation_store_mock()
    store.get_by_id.return_value = WorkloadDelegationEntity(
        name="grant",
        workspace="system",
        workload_subject="grant",
        workload_audience="nemo-helix",
        workload_workspace="default",
        auth_context=AuthContext(principal_id="creator"),
        expires_at=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
    )
    docker_job._workload_delegation_store = store
    container = MagicMock(
        id="actual-container-id", status="created", labels=owned_container_labels(step_identity_labels(test_job_step))
    )
    with (
        patch.object(docker_job, "cancel_scheduling", return_value=False),
        patch.object(docker_job, "get_container", return_value=container),
        pytest.raises(FailedToScheduleError, match="Refusing to adopt an existing container"),
    ):
        docker_job._run_container_in_thread(test_job_step, {"_nhx_workload_delegation_id": "grant"})
    store.bind_docker_container.assert_not_called()
    container.start.assert_not_called()


def test_binding_failure_records_error_and_cleans_prepared_grant(docker_job, test_job_step):
    assert docker_job._container_start_admission.acquire(blocking=False)
    store = workload_delegation_store_mock()
    store.bind_docker_container.side_effect = RuntimeError("persist failed")
    docker_job._workload_delegation_store = store
    container = MagicMock(id="docker-assigned-id")
    with (
        patch.object(docker_job, "cancel_scheduling", return_value=False),
        patch.object(docker_job, "get_container", return_value=None),
        patch.object(docker_job, "get_jobs_launcher_binary", return_value=io.BytesIO()),
        patch.object(docker_job, "_create_job_step_container", return_value=container),
        patch.object(docker_job, "_remove_container_after_failed_schedule", return_value=True) as remove,
        patch.object(docker_job, "_release_step_resources"),
    ):
        docker_job.run_container(test_job_step, {"_nhx_workload_delegation_id": "grant"})

    request = docker_job._jobs.update_job_step_status.call_args.kwargs["body"]
    assert request.status == HelixJobStatus.ERROR
    assert request.error_details == {"message": "Failed to persist Docker workload delegation binding"}
    store.revoke_by_id.assert_called_once_with("grant")
    remove.assert_called_once_with(test_job_step, reason="scheduling_error", container_args=ANY)
    container.start.assert_not_called()
    assert docker_job._container_start_admission.acquire(blocking=False)
    docker_job._container_start_admission.release()


def _launcher_in(archive: io.BytesIO) -> bytes:
    with tarfile.open(fileobj=archive) as tar:
        member = tar.getmember("jobs-launcher")
        assert member.mode == 0o755
        extracted = tar.extractfile(member)
        assert extracted is not None
        return extracted.read()


@pytest.mark.parametrize("source", ["local file", "platform API image", "configured image"])
def test_jobs_launcher_comes_from_the_local_file_else_the_launcher_image(
    docker_job, docker_client_mock, tmp_path, source: str
):
    from nemo_helix_plugin.jobs.image import get_qualified_image

    config = docker_job._execution_profile_config
    if source == "local file":
        # The platform runs in its API image, or a source checkout built the launcher.
        local = tmp_path / "jobs-launcher"
        local.write_bytes(b"local launcher")
        config.launcher_tool_path = str(local)
    elif source == "configured image":
        config.launcher_image = "registry.example/launcher:1"
    created = []
    create_container = docker_client_mock.containers.create.side_effect

    def record_created(*args, **kwargs):
        created.append(create_container(*args, **kwargs))
        return created[-1]

    docker_client_mock.containers.create.side_effect = record_created

    first, second = docker_job.get_jobs_launcher_binary(), docker_job.get_jobs_launcher_binary()

    if source == "local file":
        assert _launcher_in(first) == _launcher_in(second) == b"local launcher"
        assert created == []
        return
    assert _launcher_in(first) == _launcher_in(second) == b"launcher"
    # Copied once per image, from a labelled container that is created, never started, and removed.
    (create_call,) = docker_client_mock.containers.create.call_args_list
    image = "registry.example/launcher:1" if source == "configured image" else get_qualified_image("nhx-api")
    assert create_call.kwargs["image"] == image
    assert create_call.kwargs["labels"] == {JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER}
    (copier,) = created
    copier.get_archive.assert_called_once_with("/tools/jobs-launcher")
    copier.start.assert_not_called()
    copier.remove.assert_called_once_with(force=True)
    # Pulling a new image under the same tag takes effect for the next job.
    docker_client_mock.images.get.return_value = MagicMock(id="sha256:refreshed")
    docker_job.get_jobs_launcher_binary()
    assert len(created) == 2


@pytest.mark.parametrize("failure", ["pull denied", "stream dropped"])
def test_job_does_not_run_without_the_jobs_launcher(docker_job, docker_client_mock, test_job_step, failure: str):
    if failure == "pull denied":
        docker_client_mock.containers.create.side_effect = ImageNotFound("no such image")
        docker_client_mock.images.pull.side_effect = ImageNotFound("pull access denied")
    else:
        create_container = docker_client_mock.containers.create.side_effect

        def dropped_stream() -> Iterator[bytes]:
            yield b"partial"
            raise ChunkedEncodingError("connection dropped")

        def copier_with_dropped_stream(*args, **kwargs):
            container = create_container(*args, **kwargs)
            container.get_archive.return_value = (dropped_stream(), {})
            return container

        docker_client_mock.containers.create.side_effect = copier_with_dropped_stream
    assert docker_job._container_start_admission.acquire(blocking=False)
    with (
        patch.object(docker_job, "cancel_scheduling", return_value=False),
        patch.object(docker_job, "get_container", return_value=None),
        patch.object(docker_job, "_create_job_step_container") as create_job_container,
        patch.object(docker_job, "cleanup_task_storage_volumes") as cleanup_volumes,
    ):
        docker_job.run_container(test_job_step, {"image": "test-image", "labels": {JOB_TASK_ID_LABEL: "task-1"}})
    create_job_container.assert_not_called()
    # The step records why: the message names the path, the image, and what to configure.
    request = docker_job._jobs.update_job_step_status.call_args.kwargs["body"]
    assert request.status == HelixJobStatus.ERROR
    message = request.error_details["message"]
    assert "/tools/jobs-launcher is not on this machine" in message
    assert ("pull access denied" if failure == "pull denied" else "connection dropped") in message
    # No job container was created, so the task volumes prepared for it are removed here.
    cleanup_volumes.assert_called_once_with(test_job_step.workspace, test_job_step.job, "task-1")
