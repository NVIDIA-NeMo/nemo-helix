# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import pathlib
from unittest.mock import patch

import pytest
import yaml
from nemo_helix_plugin.capabilities import CapabilityUnavailableError, ProbeResult
from nemo_helix_plugin.jobs.constants import NHX_JOB_LOG_SOURCE_ENVVAR
from nemo_helix_plugin.jobs.execution_profiles import (
    OpenShellJobExecutionProfile,
    OpenShellJobExecutionProfileConfig,
)
from nhx.common.config import Configuration, Runtime
from nhx.core.jobs.app.providers import (
    ComputeResources,
    ContainerSpec,
    CPUExecutionProvider,
    GPUExecutionProvider,
    SubprocessExecutionProvider,
)
from nhx.core.jobs.app.schemas import HelixJobEnvironmentVariable
from nhx.core.jobs.config import JobsServiceConfig
from nhx.core.jobs.controllers.backends.base import JobExecutionProfileConfig, resolve_gpu_job_shm_size
from nhx.core.jobs.controllers.backends.config import (
    DefaultExecutionProfileConfig,
    get_default_executor_profiles_for_runtime,
    merge_executor_profiles,
)
from nhx.core.jobs.controllers.backends.docker import (
    DockerJobExecutionProfile,
    DockerJobExecutionProfileConfig,
    k8s_shm_quantity_to_docker,
)
from nhx.core.jobs.controllers.backends.kubernetes import (
    KubernetesJobExecutionProfile,
    KubernetesJobExecutionProfileConfig,
    KubernetesJobStorageConfig,
    VolcanoJobExecutionProfile,
    VolcanoJobExecutionProfileConfig,
)
from nhx.core.jobs.controllers.backends.kubernetes.common import build_resource_requirements
from nhx.core.jobs.controllers.backends.registry import BACKEND_LOADERS, BackendKey, BackendRegistry
from nhx.core.jobs.controllers.backends.subprocess import (
    SubprocessJobExecutionProfile,
    SubprocessJobExecutionProfileConfig,
)
from nhx.core.jobs.controllers.backends.test import (
    MockDockerCPUJobBackend,
    MockKubernetesCPUJobBackend,
    MockKubernetesGPUJobBackend,
)
from nhx.core.jobs.entities import HelixJob
from pydantic import ValidationError


def test_job_instantiation_and_validation(sample_job_dict):
    """Test that a job can be instantiated and has correct step configuration."""
    # Instantiate the job from the dictionary
    job = HelixJob.model_validate(sample_job_dict)

    # Validate basic job properties
    assert job.name == "docker-test-job"
    assert job.source == "curl-test"
    assert job.spec == {"parameters": {"test_param": "test_value"}}

    # Validate platform spec exists and has steps
    assert job.platform_spec is not None
    assert len(job.platform_spec.steps) == 3

    # Validate first step (CPU)
    cpu_step = job.platform_spec.steps[0]
    assert cpu_step.name == "docker-step-cpu-1"
    assert cpu_step.executor.provider == "cpu"
    assert cpu_step.executor.profile == "default"
    assert cpu_step.executor.container.image == "ubuntu:latest"
    assert cpu_step.environment == [HelixJobEnvironmentVariable(name="TEST_ENV", value="test_value")]
    assert isinstance(cpu_step.executor, CPUExecutionProvider)

    # Validate second step (GPU)
    gpu_step = job.platform_spec.steps[1]
    assert gpu_step.name == "docker-step-gpu"
    assert gpu_step.executor.provider == "gpu"
    assert gpu_step.executor.profile == "default"
    assert gpu_step.executor.container.image == "ubuntu:latest"
    assert gpu_step.environment == [HelixJobEnvironmentVariable(name="TEST_ENV", value="test_value")]
    assert gpu_step.executor.resources.num_gpus == 2
    assert isinstance(gpu_step.executor, GPUExecutionProvider)


def test_step_container_command_configuration(sample_job_dict):
    """Test that step container commands are properly configured."""
    job = HelixJob.model_validate(sample_job_dict)

    expected_command = ["c1", "c2"]
    expected_entrypoint = ["a1", "a2"]

    # Test both steps have the same command structure
    step = job.platform_spec.steps[0]
    assert step.executor.container.command == expected_command
    # Test that entrypoint_list_or_none returns None for this configuration
    assert step.executor.container.entrypoint == expected_entrypoint


def test_step_container_command_is_none(sample_job_dict):
    """Test that step container commands are properly configured when using strings."""
    job = HelixJob.model_validate(sample_job_dict)

    step = next((step for step in job.platform_spec.steps if step.name == "docker-step-no-command-or-entrypoint"), None)
    assert step is not None
    assert step.executor.container.command == []
    assert step.executor.container.entrypoint == []


def test_backend_registry_configuration(backend_registry):
    """Test that backend registry is properly configured."""
    # Validate Docker executor
    executor = backend_registry.get_backend(profile="default", provider="cpu")
    assert isinstance(executor, MockDockerCPUJobBackend)
    assert isinstance(executor._execution_profile_config, DockerJobExecutionProfileConfig)

    executor = backend_registry.get_backend(provider="cpu")
    assert isinstance(executor, MockDockerCPUJobBackend)
    assert isinstance(executor._execution_profile_config, DockerJobExecutionProfileConfig)

    executor = backend_registry.get_backend()
    assert isinstance(executor, MockDockerCPUJobBackend)
    assert isinstance(executor._execution_profile_config, DockerJobExecutionProfileConfig)

    # Test that we can get a kubernetes backend
    executor = backend_registry.get_backend(profile="k8s", provider="cpu")
    assert isinstance(executor, MockKubernetesCPUJobBackend)
    assert isinstance(executor._execution_profile_config, KubernetesJobExecutionProfileConfig)


def test_step_environment_variables(sample_job_dict):
    """Test that step environment variables are properly configured."""
    job = HelixJob.model_validate(sample_job_dict)

    # Both steps should have the same environment configuration
    for step in job.platform_spec.steps:
        assert step.environment is not None
        assert step.environment == [HelixJobEnvironmentVariable(name="TEST_ENV", value="test_value")]
        assert len(step.environment) == 1


def test_job_spec_parameters(sample_job_dict):
    """Test that job spec parameters are correctly configured."""
    job = HelixJob.model_validate(sample_job_dict)

    assert job.spec is not None
    assert "parameters" in job.spec
    assert job.spec["parameters"]["test_param"] == "test_value"


def test_full_integration_matching_test_registry(sample_job_dict, backend_registry):
    """Test full integration flow matching the test_registry.py script."""
    # Get backend and validate
    backend = backend_registry.get_backend(profile="default", provider="cpu")
    assert backend is not None

    # Create and validate job
    job = HelixJob.model_validate(sample_job_dict)
    assert job.name == "docker-test-job"
    assert len(job.platform_spec.steps) == 3

    # Validate command extraction works as expected
    first_step = job.platform_spec.steps[0]
    command_list = first_step.executor.container.command
    entrypoint_list = first_step.executor.container.entrypoint

    assert command_list is not None
    assert entrypoint_list is not None
    assert len(command_list) == 2
    assert command_list[0] == "c1"
    assert command_list[1] == "c2"

    assert entrypoint_list is not None
    assert len(entrypoint_list) == 2
    assert entrypoint_list[0] == "a1"
    assert entrypoint_list[1] == "a2"


def test_gpu_step(sample_job_dict, backend_registry):
    """Test full integration flow matching the test_registry.py script."""
    # Get backend and validate
    backend = backend_registry.get_backend(profile="default", provider="gpu")
    assert backend is not None
    assert isinstance(backend, MockKubernetesGPUJobBackend)

    # Create and validate job
    job = HelixJob.model_validate(sample_job_dict)

    step = next((step for step in job.platform_spec.steps if step.name == "docker-step-gpu"), None)
    assert step is not None
    assert step.executor.container == ContainerSpec(
        image="ubuntu:latest", entrypoint=["a1", "a2"], command=["c1", "c2"]
    )


def test_jobs_config_merge_with_defaults_docker_additional_volumes():
    """Test that Jobs config loaded from partial global_settings merges with defaults and docker additional_volume_mounts load correctly."""
    global_settings = {
        "jobs": {
            "executor_defaults": {
                "docker": {
                    "storage": {
                        "additional_volume_mounts": [
                            {
                                "volume_name": "nhx-e2e-additional-volume",
                                "mount_path": "/mnt/additional_storage",
                                "allow_create_volume": True,
                            }
                        ]
                    }
                }
            }
        }
    }
    config = Configuration.global_settings_to_service_config(global_settings, JobsServiceConfig)

    # Unspecified top-level keys keep defaults
    assert config.reconcile_interval_seconds == 2
    assert config.schedule_interval_seconds == 5

    # Docker executor_defaults: only storage.additional_volume_mounts was overridden
    docker_defaults = config.executor_defaults.docker
    assert docker_defaults.storage.volume_name == "nemo-jobs-storage"  # default unchanged
    additional = docker_defaults.storage.additional_volume_mounts
    assert len(additional) == 1
    assert additional[0].volume_name == "nhx-e2e-additional-volume"
    assert additional[0].mount_path == "/mnt/additional_storage"
    assert additional[0].allow_create_volume is True


def test_authentik_compose_jobs_config_omits_docker_workload_identity_override():
    global_settings = yaml.safe_load(
        pathlib.Path("contrib/auth/authentik/config/platform-compose-authentik.yaml").read_text(encoding="utf-8")
    )

    config = Configuration.global_settings_to_service_config(global_settings, JobsServiceConfig)

    workload_executor = next(
        executor
        for executor in config.executors
        if executor.backend == "docker" and executor.provider == "cpu" and executor.profile == "workload"
    )
    assert isinstance(workload_executor.config, DockerJobExecutionProfileConfig)
    assert "workload_identity" not in DockerJobExecutionProfileConfig.model_json_schema()["properties"]
    assert not hasattr(workload_executor.config, "workload_identity")


def test_docker_default_profiles(monkeypatch):
    # Clear caches to ensure fresh config read
    Configuration.clear_cache()
    test_dir = pathlib.Path(__file__).parent
    monkeypatch.setenv("NHX_CONFIG_FILE_PATH", str(test_dir / "fixtures" / "docker.yaml"))

    config = Configuration.get_service_config(JobsServiceConfig)
    defaults = config.executor_defaults

    assert defaults.docker is not None
    assert defaults.docker.storage.volume_name == "nemo-helix_jobs_storage"


def test_kubernetes_default_profiles(monkeypatch):
    # Clear caches to ensure fresh config read
    Configuration.clear_cache()
    test_dir = pathlib.Path(__file__).parent
    monkeypatch.setenv("NHX_CONFIG_FILE_PATH", str(test_dir / "fixtures" / "kubernetes.yaml"))

    config = Configuration.get_service_config(JobsServiceConfig)
    defaults = config.executor_defaults

    assert defaults.kubernetes_job is not None
    assert defaults.kubernetes_job.storage.pvc_name == "nemo-network-storage"
    # service_account_name defaults to "default" when not set in config
    assert defaults.kubernetes_job.service_account_name == "default"


def test_kubernetes_job_service_account_name_default():
    """KubernetesJobExecutionProfileConfig defaults service_account_name to 'default'."""
    config = KubernetesJobExecutionProfileConfig()
    assert config.service_account_name == "default"


def test_kubernetes_job_service_account_name_from_executor_defaults():
    """executor_defaults.kubernetes_job.service_account_name is loaded from global config."""
    global_settings = {
        "jobs": {
            "executor_defaults": {
                "kubernetes_job": {
                    "service_account_name": "nhx-jobs-sa",
                    "storage": {"pvc_name": "test-pvc"},
                }
            }
        }
    }
    config = Configuration.global_settings_to_service_config(global_settings, JobsServiceConfig)
    assert config.executor_defaults.kubernetes_job.service_account_name == "nhx-jobs-sa"
    assert config.executor_defaults.kubernetes_job.storage.pvc_name == "test-pvc"


def test_kubernetes_job_secret_volume_from_executor_defaults():
    """executor_defaults.kubernetes_job.storage supports Secret volume mounts."""
    global_settings = {
        "jobs": {
            "executor_defaults": {
                "kubernetes_job": {
                    "storage": {
                        "additional_volumes": [
                            {
                                "name": "trust-bundle",
                                "secret": {
                                    "secret_name": "platform-ca",
                                    "items": [{"key": "ca.crt", "path": "ca.crt"}],
                                },
                            }
                        ],
                        "additional_volume_mounts": [
                            {
                                "name": "trust-bundle",
                                "mount_path": "/etc/nhx/ca",
                                "read_only": True,
                            }
                        ],
                    },
                }
            }
        }
    }
    config = Configuration.global_settings_to_service_config(global_settings, JobsServiceConfig)

    storage = config.executor_defaults.kubernetes_job.storage
    assert storage.additional_volumes[0].secret is not None
    assert storage.additional_volumes[0].secret.secret_name == "platform-ca"
    assert storage.additional_volumes[0].secret.items[0].key == "ca.crt"
    assert storage.additional_volume_mounts[0].mount_path == "/etc/nhx/ca"
    assert storage.additional_volume_mounts[0].read_only is True


@pytest.mark.parametrize("disable_for_profile", [False, True])
def test_task_io_otlp_logs_endpoint_inherits_from_executor_defaults(disable_for_profile):
    endpoint = "http://collector.example:4318/v1/logs"
    global_settings = {
        "jobs": {
            "executor_defaults": {
                "kubernetes_job": {"task_io_otlp_logs_endpoint": endpoint},
                "volcano_job": {"task_io_otlp_logs_endpoint": endpoint},
            },
        }
    }
    jobs = Configuration.global_settings_to_service_config(global_settings, JobsServiceConfig)
    defaults = get_default_executor_profiles_for_runtime(Runtime.KUBERNETES, jobs.executor_defaults)
    assert all(str(profile.config.task_io_otlp_logs_endpoint) == endpoint for profile in defaults)

    custom_config: dict[str, str | None] = {"namespace": "jobs"}
    if disable_for_profile:
        custom_config["task_io_otlp_logs_endpoint"] = None
    profile = KubernetesJobExecutionProfile(
        provider="cpu",
        profile="default",
        config=KubernetesJobExecutionProfileConfig.model_validate(custom_config),
    )
    merged = next(
        item
        for item in merge_executor_profiles([profile], defaults)
        if item.provider == "cpu" and item.profile == "default"
    )

    assert isinstance(merged, KubernetesJobExecutionProfile)
    assert merged.config.namespace == "jobs"
    assert merged.config.task_io_otlp_logs_endpoint == (
        None if disable_for_profile else jobs.executor_defaults.kubernetes_job.task_io_otlp_logs_endpoint
    )
    assert "task_io_otlp_logs_endpoint" not in merged.model_dump(mode="json")["config"]


def test_volcano_job_service_account_name_default():
    """VolcanoJobExecutionProfileConfig defaults service_account_name to 'default'."""
    config = VolcanoJobExecutionProfileConfig()
    assert config.service_account_name == "default"


@pytest.mark.parametrize(
    "config_cls",
    [KubernetesJobExecutionProfileConfig, VolcanoJobExecutionProfileConfig],
)
def test_kubernetes_workload_identity_token_expiration_rejects_values_below_kubernetes_minimum(config_cls):
    """Projected service account token expiration must honor Kubernetes' 600 second minimum."""
    with pytest.raises(ValidationError) as exc_info:
        config_cls(workload_identity={"token_expiration_seconds": 599})

    assert "token_expiration_seconds" in str(exc_info.value)
    assert "greater than or equal to 600" in str(exc_info.value)


@pytest.mark.parametrize(
    "config_cls",
    [KubernetesJobExecutionProfileConfig, VolcanoJobExecutionProfileConfig],
)
def test_kubernetes_workload_identity_config_is_nested(config_cls):
    """Kubernetes workload identity knobs are grouped under workload_identity."""
    properties = config_cls.model_json_schema()["properties"]

    assert "workload_identity" in properties
    assert "workload_identity_token_expiration_seconds" not in properties
    assert "workload_identity_token_audience" not in properties

    config = config_cls()
    assert config.workload_identity.token_expiration_seconds == 600
    assert config.workload_identity.token_audience is None


def test_job_execution_profile_config_rejects_reserved_env_vars():
    """JobExecutionProfileConfig raises when environment contains reserved names."""
    with pytest.raises(ValidationError) as exc_info:
        JobExecutionProfileConfig(env={"NEMO_JOB_ID": "x"})
    assert "NEMO_JOB_ID" in str(exc_info.value)
    assert "reserved" in str(exc_info.value).lower()


def test_job_execution_profile_config_accepts_non_reserved_env_vars():
    """JobExecutionProfileConfig accepts non-reserved env vars (e.g. HOME)."""
    config = JobExecutionProfileConfig(env={"HOME": "/tmp"})
    assert config.env == {"HOME": "/tmp"}


@pytest.mark.parametrize("config_cls", [DockerJobExecutionProfileConfig, SubprocessJobExecutionProfileConfig])
@pytest.mark.parametrize("log_source", ["application", ""], ids=["removed-alias", "empty-value"])
def test_job_execution_profiles_reject_non_console_log_sources(
    config_cls: type[DockerJobExecutionProfileConfig] | type[SubprocessJobExecutionProfileConfig], log_source: str
) -> None:
    with pytest.raises(ValidationError, match=rf"{NHX_JOB_LOG_SOURCE_ENVVAR} must be 'console' when set"):
        config_cls(env={NHX_JOB_LOG_SOURCE_ENVVAR: log_source})


def test_default_profiles_include_subprocess_for_docker_runtime():
    profiles = get_default_executor_profiles_for_runtime(Runtime.DOCKER, DefaultExecutionProfileConfig())

    assert ("cpu", "default", "docker") in [(p.provider, p.profile, p.backend) for p in profiles]
    assert ("gpu", "default", "docker") in [(p.provider, p.profile, p.backend) for p in profiles]
    assert ("subprocess", "default", "subprocess") in [(p.provider, p.profile, p.backend) for p in profiles]


def test_default_profiles_include_subprocess_for_none_runtime():
    profiles = get_default_executor_profiles_for_runtime(Runtime.NONE, DefaultExecutionProfileConfig())

    assert [(p.provider, p.profile, p.backend) for p in profiles] == [("subprocess", "default", "subprocess")]


def test_backend_registry_resolves_subprocess_default(mock_nemo_client):
    class DummyBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            self.nemo_client = nemo_client
            self.execution_profile_config = execution_profile_config
            self.profile_name = profile_name

    profiles = get_default_executor_profiles_for_runtime(Runtime.NONE, DefaultExecutionProfileConfig())

    registry = BackendRegistry.from_config(
        nemo_client=mock_nemo_client,
        profiles=profiles,
        backends={BackendKey("subprocess", "subprocess"): lambda: DummyBackend},
    )

    assert registry.get_backend(provider="subprocess", profile="default") is not None


def test_backend_registry_skips_docker_when_unavailable(mock_nemo_client, caplog):
    class DummyBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            self.nemo_client = nemo_client
            self.execution_profile_config = execution_profile_config
            self.profile_name = profile_name

    class ExplodingDockerBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            raise AssertionError("docker backend should not be constructed when unavailable")

    profiles = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
        SubprocessJobExecutionProfile(
            profile="default",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(),
        ),
    ]

    caplog.set_level(logging.WARNING)
    with patch(
        "nhx.core.jobs.controllers.backends.registry.probe_docker",
        return_value=ProbeResult(available=False, detail="down"),
    ):
        registry = BackendRegistry.from_config(
            nemo_client=mock_nemo_client,
            profiles=profiles,
            backends={
                BackendKey("cpu", "docker"): lambda: ExplodingDockerBackend,
                BackendKey("subprocess", "subprocess"): lambda: DummyBackend,
            },
        )

    assert registry.get_backend(provider="subprocess", profile="default") is not None
    with pytest.raises(KeyError):
        registry.get_backend(provider="cpu", profile="default")
    assert "Skipping job executor profile cpu/default" in caplog.text


def test_backend_registry_boot_probe_clears_poisoned_cache(mock_nemo_client):
    """Registry boot must not permanently skip Docker after an earlier transient miss."""

    class DummyBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            self.nemo_client = nemo_client
            self.execution_profile_config = execution_profile_config
            self.profile_name = profile_name

    profiles = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
    ]

    with (
        patch("nhx.core.jobs.controllers.backends.registry.reset_capability_cache") as reset_cache,
        patch(
            "nhx.core.jobs.controllers.backends.registry.probe_docker",
            return_value=ProbeResult(available=True),
        ) as probe,
    ):
        registry = BackendRegistry.from_config(
            nemo_client=mock_nemo_client,
            profiles=profiles,
            backends={BackendKey("cpu", "docker"): lambda: DummyBackend},
        )

    reset_cache.assert_called_once_with()
    probe.assert_called_once_with()
    assert registry.get_backend(provider="cpu", profile="default") is not None


def test_backend_registry_registered_profile_keys_match_constructed_backends(mock_nemo_client):
    class DummyBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            self.nemo_client = nemo_client
            self.execution_profile_config = execution_profile_config
            self.profile_name = profile_name

    profiles = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
        SubprocessJobExecutionProfile(
            profile="default",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(),
        ),
    ]

    with patch(
        "nhx.core.jobs.controllers.backends.registry.probe_docker",
        return_value=ProbeResult(available=False, detail="down"),
    ):
        registry = BackendRegistry.from_config(
            nemo_client=mock_nemo_client,
            profiles=profiles,
            backends={
                BackendKey("cpu", "docker"): lambda: DummyBackend,
                BackendKey("subprocess", "subprocess"): lambda: DummyBackend,
            },
        )

    assert registry.registered_profile_keys() == frozenset({("subprocess", "default")})


def test_backend_registry_skips_docker_init_connection_errors(mock_nemo_client, caplog):
    from docker.errors import DockerException

    class DummyBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            self.nemo_client = nemo_client

    class FailingDockerBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            raise DockerException("Error while fetching server API version")

    profiles = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
        SubprocessJobExecutionProfile(
            profile="default",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(),
        ),
    ]

    caplog.set_level(logging.WARNING)
    with patch("nhx.core.jobs.controllers.backends.registry.probe_docker", return_value=ProbeResult(available=True)):
        registry = BackendRegistry.from_config(
            nemo_client=mock_nemo_client,
            profiles=profiles,
            backends={
                BackendKey("cpu", "docker"): lambda: FailingDockerBackend,
                BackendKey("subprocess", "subprocess"): lambda: DummyBackend,
            },
        )

    assert registry.registered_profile_keys() == frozenset({("subprocess", "default")})
    assert "Docker backend initialization failed" in caplog.text


@pytest.mark.parametrize(
    "profile",
    [
        DockerJobExecutionProfile(
            provider="cpu", profile="default", backend="docker", config=DockerJobExecutionProfileConfig()
        ),
        OpenShellJobExecutionProfile(
            provider="cpu", profile="default", backend="openshell", config=OpenShellJobExecutionProfileConfig()
        ),
    ],
    ids=["docker", "openshell"],
)
def test_backend_registry_skips_capability_unavailable(mock_nemo_client, caplog, profile):
    class UnavailableBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            raise CapabilityUnavailableError("optional dependency missing")

    caplog.set_level(logging.WARNING)
    with patch("nhx.core.jobs.controllers.backends.registry.probe_docker", return_value=ProbeResult(available=True)):
        registry = BackendRegistry.from_config(
            nemo_client=mock_nemo_client,
            profiles=[profile],
            backends={BackendKey("cpu", profile.backend): lambda: UnavailableBackend},
        )

    assert registry.registered_profile_keys() == frozenset()
    assert "optional dependency missing" in caplog.text


def test_backend_registry_propagates_non_connection_errors_for_docker(mock_nemo_client):
    class BrokenConfigDockerBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            raise ValueError("bad executor config")

    profiles = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
    ]

    with (
        patch("nhx.core.jobs.controllers.backends.registry.probe_docker", return_value=ProbeResult(available=True)),
        pytest.raises(ValueError, match="bad executor config"),
    ):
        BackendRegistry.from_config(
            nemo_client=mock_nemo_client,
            profiles=profiles,
            backends={BackendKey("cpu", "docker"): lambda: BrokenConfigDockerBackend},
        )


def test_from_config_prunes_skipped_docker_from_mutable_profiles(mock_nemo_client, caplog):
    class DummyBackend:
        def __init__(self, nemo_client, execution_profile_config, profile_name):
            self.nemo_client = nemo_client

    advertised = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
        SubprocessJobExecutionProfile(
            profile="default",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(),
        ),
    ]

    caplog.set_level(logging.WARNING)
    with patch(
        "nhx.core.jobs.controllers.backends.registry.probe_docker",
        return_value=ProbeResult(available=False, detail="down"),
    ):
        registry = BackendRegistry.from_config(
            nemo_client=mock_nemo_client,
            profiles=advertised,
            backends={
                BackendKey("cpu", "docker"): lambda: DummyBackend,
                BackendKey("subprocess", "subprocess"): lambda: DummyBackend,
            },
        )

    assert registry.registered_profile_keys() == frozenset({("subprocess", "default")})
    assert [(p.provider, p.profile, p.backend) for p in advertised] == [
        ("subprocess", "default", "subprocess"),
    ]
    assert "Removed 1 execution profile" in caplog.text


def test_subprocess_execution_profile_defaults_provider_to_subprocess():
    profile = SubprocessJobExecutionProfile(profile="default")

    assert profile.provider == "subprocess"
    assert profile.backend == "subprocess"


def test_default_profiles_exclude_subprocess_for_kubernetes_runtime():
    profiles = get_default_executor_profiles_for_runtime(Runtime.KUBERNETES, DefaultExecutionProfileConfig())

    profile_keys = [(p.provider, p.profile, p.backend) for p in profiles]

    assert ("subprocess", "default", "subprocess") not in profile_keys
    assert ("cpu", "default", "kubernetes_job") in profile_keys
    assert ("gpu", "default", "kubernetes_job") in profile_keys
    assert ("cpu", "gpu", "kubernetes_job") in profile_keys
    assert ("gpu", "gpu", "kubernetes_job") in profile_keys
    assert ("gpu_distributed", "default", "volcano_job") in profile_keys


def test_merge_executor_profiles_can_override_default_volcano_with_kubernetes_job():
    defaults = get_default_executor_profiles_for_runtime(Runtime.KUBERNETES, DefaultExecutionProfileConfig())
    custom = [
        KubernetesJobExecutionProfile(
            provider="gpu_distributed",
            profile="default",
            backend="kubernetes_job",
            config=KubernetesJobExecutionProfileConfig(namespace="authentik"),
        )
    ]

    merged = merge_executor_profiles(custom, defaults)

    profile = next(p for p in merged if p.provider == "gpu_distributed" and p.profile == "default")
    assert profile.backend == "kubernetes_job"
    assert type(profile.config) is KubernetesJobExecutionProfileConfig
    assert profile.config.namespace == "authentik"


@pytest.mark.parametrize(("scheduler", "backend"), [("volcano", "volcano_job"), ("kai", "kubernetes_job")])
def test_distributed_scheduler_picks_the_gpu_distributed_backend(scheduler, backend):
    defaults = DefaultExecutionProfileConfig(
        kubernetes_job=KubernetesJobExecutionProfileConfig(scheduler_name="kai-scheduler", queue="helix")
    )

    profiles = get_default_executor_profiles_for_runtime(Runtime.KUBERNETES, defaults, distributed_scheduler=scheduler)

    assert next(p for p in profiles if p.provider == "gpu_distributed").backend == backend


def test_kai_distributed_scheduler_requires_scheduler_name():
    from nhx.core.jobs.config import JobsServiceConfig

    with pytest.raises(ValueError, match="scheduler_name"):
        JobsServiceConfig(distributed_scheduler="kai")


def test_merge_executor_profiles_skips_container_backends_for_none_runtime(caplog):
    defaults = get_default_executor_profiles_for_runtime(Runtime.NONE, DefaultExecutionProfileConfig())
    custom = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="custom-docker",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
        KubernetesJobExecutionProfile(
            provider="gpu",
            profile="custom-k8s",
            backend="kubernetes_job",
            config=KubernetesJobExecutionProfileConfig(),
        ),
        VolcanoJobExecutionProfile(
            provider="gpu_distributed",
            profile="custom-volcano",
            backend="volcano_job",
            config=VolcanoJobExecutionProfileConfig(),
        ),
        SubprocessJobExecutionProfile(
            profile="custom-subprocess",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(),
        ),
    ]

    caplog.set_level(logging.WARNING)
    with patch(
        "nhx.core.jobs.controllers.backends.config.probe_docker",
        return_value=ProbeResult(available=False, detail="down"),
    ) as validate:
        merged = merge_executor_profiles(custom, defaults, runtime=Runtime.NONE)

    assert [(p.provider, p.profile, p.backend) for p in merged] == [
        ("subprocess", "default", "subprocess"),
        ("subprocess", "custom-subprocess", "subprocess"),
    ]
    validate.assert_called_once()
    assert "Skipping executor profile cpu/custom-docker" in caplog.text
    assert "Skipping executor profile gpu/custom-k8s" in caplog.text
    assert "Skipping executor profile gpu_distributed/custom-volcano" in caplog.text


def test_merge_executor_profiles_skips_docker_when_unavailable_under_docker_runtime(caplog):
    defaults = get_default_executor_profiles_for_runtime(Runtime.DOCKER, DefaultExecutionProfileConfig())
    custom = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="garak",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
        SubprocessJobExecutionProfile(
            profile="custom-subprocess",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(),
        ),
    ]

    caplog.set_level(logging.WARNING)
    with patch(
        "nhx.core.jobs.controllers.backends.config.probe_docker",
        return_value=ProbeResult(available=False, detail="down"),
    ) as validate:
        merged = merge_executor_profiles(custom, defaults, runtime=Runtime.DOCKER)

    assert [(p.provider, p.profile, p.backend) for p in merged] == [
        ("subprocess", "default", "subprocess"),
        ("subprocess", "custom-subprocess", "subprocess"),
    ]
    validate.assert_called_once()
    assert "because Docker is unavailable" in caplog.text


def test_merge_executor_profiles_keeps_docker_executor_for_none_runtime_when_docker_is_available():
    defaults = get_default_executor_profiles_for_runtime(Runtime.NONE, DefaultExecutionProfileConfig())
    custom = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="workload",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        )
    ]

    with patch(
        "nhx.core.jobs.controllers.backends.config.probe_docker", return_value=ProbeResult(available=True)
    ) as validate:
        merged = merge_executor_profiles(custom, defaults, runtime=Runtime.NONE)

    assert [(p.provider, p.profile, p.backend) for p in merged] == [
        ("subprocess", "default", "subprocess"),
        ("cpu", "workload", "docker"),
    ]
    validate.assert_called_once()


def test_backend_registry_supports_gpu_distributed_kubernetes_job_override():
    assert BackendKey("gpu_distributed", "kubernetes_job") in BACKEND_LOADERS


def test_merged_profiles():
    default_executors = [
        *get_default_executor_profiles_for_runtime(
            runtime=Runtime.KUBERNETES,
            defaults=DefaultExecutionProfileConfig(
                kubernetes_job=KubernetesJobExecutionProfileConfig(
                    storage=KubernetesJobStorageConfig(
                        pvc_name="default-pvc",
                    ),
                ),
                volcano_job=VolcanoJobExecutionProfileConfig(
                    storage=KubernetesJobStorageConfig(
                        pvc_name="default-pvc",
                    ),
                ),
            ),
        ),
        *[
            p
            for p in get_default_executor_profiles_for_runtime(
                runtime=Runtime.DOCKER, defaults=DefaultExecutionProfileConfig()
            )
            if p.provider == "subprocess"
        ],
    ]

    assert len(default_executors) == 6
    # Assert that the storage config is set correctly
    for executor in default_executors:
        if hasattr(executor.config, "storage"):
            assert executor.config.storage.pvc_name == "default-pvc"

    custom_executor_profiles = [
        # Override the default GPU profile
        KubernetesJobExecutionProfile(
            provider="gpu",
            profile="default",
            backend="kubernetes_job",
            config=KubernetesJobExecutionProfileConfig(
                namespace="custom-namespace",
            ),
        ),
        # Add a custom profile with a non-default name
        KubernetesJobExecutionProfile(
            provider="gpu",
            profile="high_mem",
            backend="kubernetes_job",
            config=KubernetesJobExecutionProfileConfig(ttl_seconds_active=3600),
        ),
    ]

    merged = merge_executor_profiles(custom_executor_profiles, default_executors)

    assert len(merged) == 7

    cpu_default = next((p for p in merged if p.provider == "cpu" and p.profile == "default"), None)
    assert cpu_default is not None
    assert type(cpu_default.config) is KubernetesJobExecutionProfileConfig
    assert cpu_default.config.namespace is None
    assert cpu_default.config.storage.pvc_name == "default-pvc"

    gpu_default = next((p for p in merged if p.provider == "gpu" and p.profile == "default"), None)
    assert gpu_default is not None
    assert type(gpu_default.config) is KubernetesJobExecutionProfileConfig
    assert gpu_default.config.namespace == "custom-namespace"
    assert gpu_default.config.storage.pvc_name == "default-pvc"

    gpu_high_mem = next((p for p in merged if p.provider == "gpu" and p.profile == "high_mem"), None)
    assert gpu_high_mem is not None
    assert type(gpu_high_mem.config) is KubernetesJobExecutionProfileConfig
    assert gpu_high_mem.config.ttl_seconds_active == 3600

    gpu_distributed = next((p for p in merged if p.provider == "gpu_distributed" and p.profile == "default"), None)
    assert gpu_distributed is not None
    assert type(gpu_distributed.config) is VolcanoJobExecutionProfileConfig
    assert gpu_distributed.config.storage.pvc_name == "default-pvc"

    subprocess_default = next((p for p in merged if p.provider == "subprocess" and p.profile == "default"), None)
    assert subprocess_default is not None
    assert type(subprocess_default.config) is SubprocessJobExecutionProfileConfig


def test_merge_executor_profiles_replaces_when_backend_or_config_type_differs():
    default_executors = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(ttl_seconds_active=123),
        )
    ]
    custom_executors = [
        KubernetesJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="kubernetes_job",
            config=KubernetesJobExecutionProfileConfig(namespace="custom-namespace"),
        )
    ]

    merged = merge_executor_profiles(custom_executors, default_executors)

    assert len(merged) == 1
    assert merged[0].backend == "kubernetes_job"
    assert type(merged[0].config) is KubernetesJobExecutionProfileConfig
    assert merged[0].config.namespace == "custom-namespace"


def test_merge_executor_profiles_replaces_default_with_subprocess_profile():
    default_executors = [
        SubprocessJobExecutionProfile(
            profile="default",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(ttl_seconds_active=123),
        )
    ]
    custom_executors = [
        SubprocessJobExecutionProfile(
            profile="default",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(working_directory="/tmp/custom-subprocess-jobs"),
        )
    ]

    merged = merge_executor_profiles(custom_executors, default_executors)

    assert len(merged) == 1
    assert merged[0].backend == "subprocess"
    assert type(merged[0].config) is SubprocessJobExecutionProfileConfig
    assert merged[0].config.working_directory == "/tmp/custom-subprocess-jobs"
    assert merged[0].config.ttl_seconds_active == 123


def test_merge_executor_profiles_keeps_subprocess_override_for_none_runtime(caplog):
    caplog.set_level(logging.WARNING)
    default_executors = get_default_executor_profiles_for_runtime(Runtime.NONE, DefaultExecutionProfileConfig())
    custom_executors = [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="default",
            backend="docker",
            config=DockerJobExecutionProfileConfig(),
        ),
        KubernetesJobExecutionProfile(
            provider="gpu",
            profile="default",
            backend="kubernetes_job",
            config=KubernetesJobExecutionProfileConfig(namespace="custom-namespace"),
        ),
        SubprocessJobExecutionProfile(
            profile="default",
            backend="subprocess",
            config=SubprocessJobExecutionProfileConfig(working_directory="/tmp/custom-subprocess-jobs"),
        ),
    ]

    with patch(
        "nhx.core.jobs.controllers.backends.config.probe_docker",
        return_value=ProbeResult(available=False, detail="down"),
    ):
        merged = merge_executor_profiles(custom_executors, default_executors, runtime=Runtime.NONE)

    assert [(p.provider, p.profile, p.backend) for p in merged] == [("subprocess", "default", "subprocess")]
    assert type(merged[0].config) is SubprocessJobExecutionProfileConfig
    assert merged[0].config.working_directory == "/tmp/custom-subprocess-jobs"
    assert "Skipping executor profile cpu/default using backend 'docker'" in caplog.text
    assert "Skipping executor profile gpu/default using backend 'kubernetes_job'" in caplog.text


def test_subprocess_execution_provider_requires_command():
    assert SubprocessExecutionProvider(command=["python", "-m", "task"]).command == ["python", "-m", "task"]

    with pytest.raises(ValidationError, match="command"):
        SubprocessExecutionProvider(command=[])


def test_resolve_gpu_job_shm_size_defaults_and_override():
    assert resolve_gpu_job_shm_size(None, None, 2) == "16Gi"
    executor = ComputeResources(shm_size="4Gi")
    assert resolve_gpu_job_shm_size(executor, None, 2) == "4Gi"
    profile = ComputeResources(shm_size="8Gi")
    assert resolve_gpu_job_shm_size(None, profile, 1) == "8Gi"
    # The larger of the step floor and the operator profile is mounted.
    assert resolve_gpu_job_shm_size(executor, profile, 1) == "8Gi"
    assert resolve_gpu_job_shm_size(ComputeResources(shm_size="64Gi"), profile, 1) == "64Gi"
    assert resolve_gpu_job_shm_size(ComputeResources(shm_size="512Mi"), ComputeResources(shm_size="2Gi"), 1) == "2Gi"
    assert resolve_gpu_job_shm_size(ComputeResources(shm_size="32Gi"), ComputeResources(shm_size="32Gi"), 1) == "32Gi"


def test_k8s_shm_quantity_to_docker():
    assert k8s_shm_quantity_to_docker("1Gi") == "1g"
    assert k8s_shm_quantity_to_docker("512Mi") == "512m"


def test_compute_resources_shm_size_validation():
    assert ComputeResources(shm_size="1Gi").shm_size == "1Gi"
    assert ComputeResources(shm_size="  2Gi  ").shm_size == "2Gi"
    assert ComputeResources(shm_size="512Mi").shm_size == "512Mi"
    assert ComputeResources(shm_size="2G").shm_size == "2G"
    assert ComputeResources(shm_size="128M").shm_size == "128M"

    with pytest.raises(ValidationError):
        ComputeResources(shm_size="1Ti")

    with pytest.raises(ValidationError):
        ComputeResources(shm_size="10")

    with pytest.raises(ValidationError):
        ComputeResources(shm_size="1Ki")

    with pytest.raises(ValidationError):
        ComputeResources(shm_size="1Ei")

    with pytest.raises(ValidationError) as exc:
        ComputeResources(shm_size="not-a-quantity")
    assert "shm_size" in str(exc.value).lower() or "suffix" in str(exc.value).lower()

    with pytest.raises(ValidationError):
        ComputeResources(shm_size="")

    with pytest.raises(ValidationError):
        ComputeResources(shm_size="   ")


def test_jobs_concurrency_defaults_when_absent():
    """Configs that predate the concurrency fields still load and resolve to defaults."""
    config = Configuration.global_settings_to_service_config({"jobs": {}}, JobsServiceConfig)

    assert config.max_active_jobs_per_user == 50
    assert config.max_active_jobs_per_workspace == 200
    assert config.executor_defaults.docker.max_active_jobs == 8
    assert config.executor_defaults.subprocess.max_active_jobs == 8
    assert config.executor_defaults.kubernetes_job.max_active_jobs == 500
    assert config.executor_defaults.volcano_job.max_active_jobs == 500


def test_jobs_concurrency_yaml_overrides():
    global_settings = {
        "jobs": {
            "max_active_jobs_per_user": 5,
            "max_active_jobs_per_workspace": 20,
            "executor_defaults": {"kubernetes_job": {"max_active_jobs": 100}, "docker": {"max_active_jobs": 2}},
        }
    }
    config = Configuration.global_settings_to_service_config(global_settings, JobsServiceConfig)

    assert config.max_active_jobs_per_user == 5
    assert config.max_active_jobs_per_workspace == 20
    assert config.executor_defaults.kubernetes_job.max_active_jobs == 100
    assert config.executor_defaults.docker.max_active_jobs == 2
    assert config.executor_defaults.subprocess.max_active_jobs == 8


def test_jobs_concurrency_env_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NHX_JOBS_MAX_ACTIVE_JOBS_PER_USER", "7")
    monkeypatch.setenv("NHX_JOBS_MAX_ACTIVE_JOBS_PER_WORKSPACE", "30")
    config = JobsServiceConfig()

    assert config.max_active_jobs_per_user == 7
    assert config.max_active_jobs_per_workspace == 30


@pytest.mark.parametrize("value", [0, -1])
def test_jobs_concurrency_rejects_non_positive(value: int):
    with pytest.raises(ValueError):
        Configuration.global_settings_to_service_config(
            {"jobs": {"max_active_jobs_per_user": value}}, JobsServiceConfig
        )


def test_jobs_reconciler_defaults_keep_serial_sync_and_bounded_concurrency_knob():
    config = JobsServiceConfig()

    assert config.housekeeping_interval_seconds == 30
    assert config.max_concurrent_step_syncs == 1
    assert JobsServiceConfig(max_concurrent_step_syncs=16).max_concurrent_step_syncs == 16
    with pytest.raises(ValidationError):
        JobsServiceConfig(max_concurrent_step_syncs=17)


def test_a_configured_profile_keeps_its_ephemeral_storage_through_the_default_merge():
    global_settings = {
        "jobs": {
            "executors": [
                {
                    "provider": "cpu",
                    "profile": "default",
                    "backend": "kubernetes_job",
                    "config": {
                        "resources": {
                            "requests": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "10Gi"},
                            "limits": {"cpu": "8", "memory": "8Gi", "ephemeral-storage": "16Gi"},
                        }
                    },
                }
            ],
            "executor_defaults": {"kubernetes_job": {"namespace": "jobs"}},
        }
    }
    jobs = Configuration.global_settings_to_service_config(global_settings, JobsServiceConfig)
    defaults = get_default_executor_profiles_for_runtime(Runtime.KUBERNETES, jobs.executor_defaults)
    merged = next(
        item
        for item in merge_executor_profiles(jobs.executors, defaults)
        if item.provider == "cpu" and item.profile == "default"
    )

    assert isinstance(merged, KubernetesJobExecutionProfile)
    assert merged.config.namespace == "jobs", "the partial profile still inherits the chart defaults"
    requirements = build_resource_requirements(merged.config.resources, num_gpus=None)
    assert requirements.requests == {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "10Gi"}
    assert requirements.limits == {"cpu": "8", "memory": "8Gi", "ephemeral-storage": "16Gi"}


def test_ephemeral_storage_uses_the_kubernetes_name_on_the_wire():
    resources = ComputeResources.model_validate({"requests": {"ephemeral-storage": "10Gi"}})

    assert resources.requests.ephemeral_storage == "10Gi"
    assert resources.model_dump(mode="json", by_alias=True, exclude_none=True)["requests"] == {
        "ephemeral-storage": "10Gi"
    }
    assert ComputeResources(limits={"ephemeral_storage": "16Gi"}).limits.ephemeral_storage == "16Gi"
