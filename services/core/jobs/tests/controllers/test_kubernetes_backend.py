# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from kubernetes import client
from kubernetes.client.rest import ApiException
from nemo_helix_plugin.client.errors import NemoClientError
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
from nemo_helix_plugin.jobs.execution_profiles import KubernetesKeyToPath
from nemo_helix_plugin.jobs.spec import StepIngressRule, StepNetwork, TcpPortRange
from nhx.common.auth import (
    KUBERNETES_POD_UID_REFERENCE_NAME,
    NHX_PRINCIPAL_ENVVAR,
    WorkloadDelegationAlreadyActiveError,
    WorkloadDelegationConflictError,
    reference_delegation_name,
)
from nhx.common.config import HelixConfig, ImagePullSecret
from nhx.common.jobs.constants import (
    EPHEMERAL_TASK_STORAGE_PATH_ENVVAR,
    NEMO_JOB_FILESET_ENVVAR,
    NEMO_JOB_WORKSPACE_ENVVAR,
    PERSISTENT_JOB_STORAGE_PATH_ENVVAR,
)
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.common.observability.otel import OTELSettings
from nhx.common.observability.otel import settings as otel_settings
from nhx.core.jobs.api.v2.jobs.schemas import HelixJobStepWithContext
from nhx.core.jobs.app.constants import (
    JOB_EXECUTION_BACKEND_LABEL,
    JOB_EXECUTION_PROFILE_LABEL,
    JOB_ID_LABEL,
    JOB_MANAGED_BY_JOBS_CONTROLLER,
    JOB_MANAGED_BY_LABEL,
    JOB_STEP_ID_LABEL,
    JOB_STEP_NAME_LABEL,
    JOB_TYPE_LABEL,
    JOB_TYPE_STORAGE_CLEANUP,
    JOB_UID_LABEL,
    JOB_USES_PERSISTENT_STORAGE_LABEL,
    JOB_WORKSPACE_ID_LABEL,
    KUBE_JOB_SELECTOR_LABELS,
)
from nhx.core.jobs.app.providers import ContainerSpec, CPUExecutionProvider, GPUExecutionProvider
from nhx.core.jobs.app.schemas import (
    HelixJobEnvironmentVariable,
    HelixJobSecretEnvironmentVariableRef,
    HelixJobStepSpec,
    StepLifecycle,
)
from nhx.core.jobs.controllers.backends.base import (
    CANCELLED_WORKLOAD_BATCH_SIZE,
    NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR,
    WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR,
    WORKLOAD_IDENTITY_TOKEN_FILE_PATH,
    WORKLOAD_IDENTITY_VOLUME_NAME,
    WORKLOAD_IDENTITY_VOLUME_PATH,
    JobUpdate,
)
from nhx.core.jobs.controllers.backends.exceptions import FailedToScheduleError, JobStorageError, SchedulingDeferred
from nhx.core.jobs.controllers.backends.kubernetes import KubernetesJobExecutionProfileConfig
from nhx.core.jobs.controllers.backends.kubernetes.common import (
    JOB_DSHM_VOLUME_NAME,
    JOB_STORAGE_VOLUME_NAME,
    OWNER_ID_LABEL,
    UNSTARTED_PAUSE_MESSAGE,
    KubernetesConfigMapVolume,
    KubernetesEmptyDirVolume,
    KubernetesJobStorageConfig,
    KubernetesObjectMetadata,
    KubernetesPersistentVolumeClaim,
    KubernetesSecretVolume,
    KubernetesVolume,
    KubernetesVolumeMount,
    PodStatus,
    _storage_cleanup_job_name,
    build_affinity,
    build_image_pull_secrets,
    build_metadata,
    build_pod_security_context,
    build_step_network_policy,
    build_tolerations,
    classify_task_containers,
    cleanup_job_persistent_storage,
    cleanup_workload_persistent_storage,
    common_labels_for_step,
    create_configmap,
    create_step_network_policy,
    delete_configmap,
    delete_step_network_policy,
    first_task_image_id,
    last_task_exit_time,
    name_for_step,
    reclaim_job_persistent_storage,
    task_never_started,
    volume_to_k8s,
)
from nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job import (
    CPUKubernetesJobBackend,
    GPUKubernetesJobBackend,
)
from nhx.core.jobs.controllers.backends.workload_tokens import WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS
from pydantic import ValidationError

DEFAULT_STORAGE = KubernetesJobStorageConfig(pvc_name="job-storage-pvc")
DEFAULT_JOB_METADATA = KubernetesObjectMetadata(
    labels={"owner": "alpha"}, annotations={"example.com/annotation": "bravo"}
)
DEFAULT_POD_METADATA = KubernetesObjectMetadata(labels={"foo": "bar"}, annotations={"example.com/annotation": "value"})


def _kubernetes_job_for_step(
    step: HelixJobStepWithContext,
    *,
    status: client.V1JobStatus | None = None,
    service_account_name: str = "default",
) -> client.V1Job:
    labels = common_labels_for_step(step)
    labels[JOB_EXECUTION_BACKEND_LABEL] = "kubernetes_job"
    labels[JOB_EXECUTION_PROFILE_LABEL] = "default"
    return client.V1Job(
        metadata=client.V1ObjectMeta(
            name=name_for_step(step),
            namespace="test-namespace",
            labels=labels,
        ),
        spec=client.V1JobSpec(
            template=client.V1PodTemplateSpec(
                spec=client.V1PodSpec(
                    containers=[],
                    service_account_name=service_account_name,
                )
            )
        ),
        status=status
        or client.V1JobStatus(
            active=1,
            completion_time=None,
            failed=None,
            succeeded=None,
        ),
    )


def _kubernetes_pod(uid: str, *, phase: str = "Running") -> client.V1Pod:
    return client.V1Pod(
        metadata=client.V1ObjectMeta(
            name=f"pod-{uid}",
            namespace="test-namespace",
            uid=uid,
        ),
        status=client.V1PodStatus(
            phase=phase,
            container_statuses=[
                client.V1ContainerStatus(
                    image="test-image",
                    image_id="test-image-id",
                    name="nemo-job-task",
                    ready=phase == "Running",
                    restart_count=0,
                    state=client.V1ContainerState(
                        running=client.V1ContainerStateRunning(started_at=datetime.datetime.now(datetime.timezone.utc))
                        if phase == "Running"
                        else None,
                        terminated=client.V1ContainerStateTerminated(
                            exit_code=0,
                            reason="Completed",
                        )
                        if phase == "Succeeded"
                        else None,
                    ),
                )
            ],
        ),
    )


@pytest.fixture
def workload_exchange_auth_config():
    return SimpleNamespace(
        oidc=SimpleNamespace(
            workload=SimpleNamespace(client_id="nemo-helix-workload", audience="nemo-helix"),
            audience=None,
        )
    )


@pytest.fixture
def kubernetes_client_mock():
    """Mock Kubernetes client for testing."""

    batch_v1_mock = MagicMock()
    core_v1_mock = MagicMock()
    with (
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.BatchV1Api",
            return_value=batch_v1_mock,
        ),
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.CoreV1Api",
            return_value=core_v1_mock,
        ),
    ):
        yield {"batch_v1": batch_v1_mock, "core_v1": core_v1_mock}


@pytest.fixture
def kubernetes_execution_profile_config():
    """Create a test Kubernetes execution profile."""
    return KubernetesJobExecutionProfileConfig(
        namespace="test-namespace",
        ttl_seconds_after_finished=300,
        tolerations=[
            {"key": "nvidia.com/gpu", "operator": "Equal", "value": "true", "effect": "NoSchedule"},
            {"key": "node-type", "operator": "Equal", "value": "gpu", "effect": "NoSchedule"},
        ],
        node_selector={"accelerator": "nvidia-tesla-v100", "node-type": "gpu"},
        affinity={
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64"]},
                                {
                                    "key": "node.kubernetes.io/instance-type",
                                    "operator": "In",
                                    "values": ["p3.2xlarge", "p3.8xlarge"],
                                },
                            ]
                        }
                    ]
                }
            }
        },
        job_metadata=DEFAULT_JOB_METADATA,
        pod_metadata=DEFAULT_POD_METADATA,
        storage=DEFAULT_STORAGE,
    )


@pytest.fixture
def cpu_execution_provider():
    """Create a test CPU execution provider."""
    return CPUExecutionProvider(
        container=ContainerSpec(
            image="nvidia/cuda:11.8-runtime-ubuntu20.04",
            command=["python", "-c", "print('Hello World')"],
        ),
    )


@pytest.fixture
def kubernetes_job(
    mock_nemo_client,
    kubernetes_client_mock,
    kubernetes_execution_profile_config,
    mock_platform_config,
):
    """Create a KubernetesJob instance with mocked clients."""
    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.common.load_incluster_config"),
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.common.get_platform_config",
            return_value=mock_platform_config,
        ),
    ):
        # Convert the Pydantic model to dict format expected by the base class
        k8s_job = CPUKubernetesJobBackend(mock_nemo_client, kubernetes_execution_profile_config, profile_name="default")
        k8s_job._batch_v1 = kubernetes_client_mock["batch_v1"]
        k8s_job._core_v1 = kubernetes_client_mock["core_v1"]
        yield k8s_job


def test_kubernetes_volume_to_k8s_pvc():
    """Test conversion of KubernetesVolume with PVC to V1Volume."""

    pvc_config = KubernetesPersistentVolumeClaim(claim_name="test-pvc")
    volume_config = KubernetesVolume(name="test-volume", persistent_volume_claim=pvc_config)

    k8s_volume = volume_to_k8s(volume_config)

    assert k8s_volume is not None
    assert k8s_volume.name == "test-volume"
    assert k8s_volume.persistent_volume_claim is not None
    assert k8s_volume.persistent_volume_claim.claim_name == "test-pvc"


def test_kubernetes_volume_to_k8s_empty_dir():
    """Test conversion of KubernetesVolume with EmptyDir to V1Volume."""

    empty_dir_config = KubernetesEmptyDirVolume(medium="Memory", size_limit="1Gi")
    volume_config = KubernetesVolume(name="test-volume", empty_dir=empty_dir_config)

    k8s_volume = volume_to_k8s(volume_config)

    assert k8s_volume is not None
    assert k8s_volume.name == "test-volume"
    assert k8s_volume.empty_dir is not None
    assert k8s_volume.empty_dir.medium == "Memory"
    assert k8s_volume.empty_dir.size_limit == "1Gi"


def test_kubernetes_volume_to_k8s_secret():
    """Test conversion of KubernetesVolume with Secret to V1Volume."""

    secret_config = KubernetesSecretVolume(
        secret_name="test-secret",
        items=[KubernetesKeyToPath(key="ca.crt", path="ca.crt")],
    )
    volume_config = KubernetesVolume(name="test-volume", secret=secret_config)

    k8s_volume = volume_to_k8s(volume_config)

    assert k8s_volume is not None
    assert k8s_volume.name == "test-volume"
    assert k8s_volume.secret is not None
    assert k8s_volume.secret.secret_name == "test-secret"
    assert k8s_volume.secret.items[0].key == "ca.crt"
    assert k8s_volume.secret.items[0].path == "ca.crt"


def test_kubernetes_volume_to_k8s_config_map():
    """Test conversion of KubernetesVolume with ConfigMap to V1Volume."""

    config_map_config = KubernetesConfigMapVolume(
        name="test-config-map",
        items=[KubernetesKeyToPath(key="trust-bundle.pem", path="ca.crt")],
    )
    volume_config = KubernetesVolume(name="test-volume", config_map=config_map_config)

    k8s_volume = volume_to_k8s(volume_config)

    assert k8s_volume is not None
    assert k8s_volume.name == "test-volume"
    assert k8s_volume.config_map is not None
    assert k8s_volume.config_map.name == "test-config-map"
    assert k8s_volume.config_map.items[0].key == "trust-bundle.pem"
    assert k8s_volume.config_map.items[0].path == "ca.crt"


def test_kubernetes_volume_invalid_configuration():
    """Test that invalid KubernetesVolume configuration raises ValueError."""

    # Neither PVC nor EmptyDir specified
    with pytest.raises(ValueError, match="Exactly one of"):
        KubernetesVolume(name="invalid-volume")

    # Both PVC and EmptyDir specified
    pvc_config = KubernetesPersistentVolumeClaim(claim_name="test-pvc")
    empty_dir_config = KubernetesEmptyDirVolume()
    with pytest.raises(ValueError, match="Exactly one of"):
        KubernetesVolume(name="invalid-volume", persistent_volume_claim=pvc_config, empty_dir=empty_dir_config)


def test_kubernetes_volume_json_schema_requires_exactly_one_source():
    """Test OpenAPI schema requires exactly one non-null KubernetesVolume source."""

    schema = KubernetesVolume.model_json_schema()
    validator = Draft202012Validator(schema)

    assert "name" in schema["required"]
    assert schema["oneOf"] == [
        {
            "required": ["persistent_volume_claim"],
            "properties": {"persistent_volume_claim": {"not": {"type": "null"}}},
        },
        {"required": ["empty_dir"], "properties": {"empty_dir": {"not": {"type": "null"}}}},
        {"required": ["secret"], "properties": {"secret": {"not": {"type": "null"}}}},
        {"required": ["config_map"], "properties": {"config_map": {"not": {"type": "null"}}}},
    ]

    validator.validate({"name": "pvc-volume", "persistent_volume_claim": {"claim_name": "test-pvc"}})
    validator.validate({"name": "empty-dir-volume", "empty_dir": {}})
    validator.validate({"name": "secret-volume", "secret": {"secret_name": "test-secret"}})
    validator.validate({"name": "config-map-volume", "config_map": {"name": "test-config-map"}})

    with pytest.raises(JsonSchemaValidationError):
        validator.validate({"name": "missing-source"})

    with pytest.raises(JsonSchemaValidationError):
        validator.validate(
            {
                "name": "multiple-sources",
                "persistent_volume_claim": {"claim_name": "test-pvc"},
                "empty_dir": {},
            }
        )

    with pytest.raises(JsonSchemaValidationError):
        validator.validate({"name": "null-source", "persistent_volume_claim": None})


def test_build_metadata():
    """Test building Kubernetes metadata from configuration."""

    labels = {"app": "test-app", "env": "production"}
    metadata_config = KubernetesObjectMetadata(labels={"owner": "team-a"}, annotations={"annotation1": "value1"})

    # Test the happy path
    metadata = build_metadata(labels, metadata_config)

    assert metadata is not None
    assert metadata.labels is not None
    assert metadata.annotations is not None

    # Check labels
    assert metadata.labels["app"] == "test-app"
    assert metadata.labels["env"] == "production"
    assert metadata.labels["owner"] == "team-a"

    # Check annotations
    assert metadata.annotations["annotation1"] == "value1"

    # Test no labels provided
    metadata_no_labels = build_metadata(None, metadata_config)
    assert metadata_no_labels is not None
    assert metadata_no_labels.labels == {"owner": "team-a"}
    assert metadata_no_labels.annotations == {"annotation1": "value1"}

    # Test no metadata provided
    metadata_no_config = build_metadata(labels, None)
    assert metadata_no_config is not None
    assert metadata_no_config.labels == labels
    assert metadata_no_config.annotations is None

    # Test to ensure that the original labels dict is not modified
    original_labels = {"original": "label"}
    metadata = build_metadata(original_labels, metadata_config)
    assert "original" in original_labels
    assert "owner" not in original_labels  # Ensure original dict is unchanged


def test_build_image_pull_secrets(mock_platform_config):
    """Test building Kubernetes image pull secrets from configuration."""
    with patch(
        "nhx.core.jobs.controllers.backends.kubernetes.common.get_platform_config",
        return_value=mock_platform_config,
    ):
        # Test with empty list - should return global secrets only
        secrets = build_image_pull_secrets([])
        assert len(secrets) == 1
        assert secrets[0].name == "global-pull-secret"

        # Test with additional secrets
        additional_secrets = [
            ImagePullSecret(name="custom-secret-1"),
            ImagePullSecret(name="custom-secret-2"),
        ]
        secrets = build_image_pull_secrets(additional_secrets)
        assert len(secrets) == 3
        secret_names = {s.name for s in secrets}
        assert secret_names == {"global-pull-secret", "custom-secret-1", "custom-secret-2"}

        # Test deduplication - when local secret has same name as global
        duplicate_secrets = [ImagePullSecret(name="global-pull-secret")]
        secrets = build_image_pull_secrets(duplicate_secrets)
        assert len(secrets) == 1
        assert secrets[0].name == "global-pull-secret"


def test_create_configmap_includes_managed_by_labels(test_step_pending):
    """ConfigMaps created for job steps must include the correct labels so only jobs-controller ConfigMaps are cleaned up.

    Verifies that create_configmap uses labels from KUBE_JOB_SELECTOR_LABELS (app, JOB_MANAGED_BY_LABEL)
    so list/delete by label_selector only targets our ConfigMaps.
    """
    mock_core_v1 = MagicMock()
    create_configmap(mock_core_v1, "test-namespace", test_step_pending)
    mock_core_v1.create_namespaced_config_map.assert_called_once()
    call_kwargs = mock_core_v1.create_namespaced_config_map.call_args.kwargs
    body = call_kwargs["body"]
    labels = body.metadata.labels

    # Must include both selector labels so cleanup can find and safely delete only our ConfigMaps
    for key, value in KUBE_JOB_SELECTOR_LABELS.items():
        assert labels.get(key) == value, f"ConfigMap missing label {key}={value}"
    assert labels[JOB_MANAGED_BY_LABEL] == JOB_MANAGED_BY_JOBS_CONTROLLER
    assert labels.get("app") == "nemo-job"

    # Step/job labels from common_labels_for_step should also be present
    assert labels.get(JOB_ID_LABEL) == test_step_pending.job
    assert labels.get(JOB_STEP_NAME_LABEL) == test_step_pending.name
    assert labels.get(JOB_WORKSPACE_ID_LABEL) == test_step_pending.workspace
    assert call_kwargs["namespace"] == "test-namespace"


def test_common_labels_for_step_includes_required_cleanup_labels(test_step_pending):
    """common_labels_for_step returns labels required by cleanup_steps to identify and process jobs."""
    labels = common_labels_for_step(test_step_pending)
    assert labels[JOB_ID_LABEL] == test_step_pending.job
    assert labels[JOB_STEP_NAME_LABEL] == test_step_pending.name
    assert labels[JOB_WORKSPACE_ID_LABEL] == test_step_pending.workspace


def test_delete_configmap_only_deletes_when_managed_by_jobs_controller():
    """delete_configmap must only delete ConfigMaps that have JOB_MANAGED_BY_LABEL=JOB_MANAGED_BY_JOBS_CONTROLLER."""
    mock_core_v1 = MagicMock()
    namespace, name = "test-namespace", "test-step-id"

    # Case 1: ConfigMap exists and has the label -> delete is called
    mock_core_v1.read_namespaced_config_map.return_value = MagicMock(
        metadata=MagicMock(labels={JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER})
    )
    delete_configmap(mock_core_v1, namespace, name)
    mock_core_v1.read_namespaced_config_map.assert_called_once_with(name=name, namespace=namespace)
    mock_core_v1.delete_namespaced_config_map.assert_called_once_with(name=name, namespace=namespace)

    mock_core_v1.reset_mock()

    # Case 2: ConfigMap exists but does not have the label -> delete is NOT called
    mock_core_v1.read_namespaced_config_map.return_value = MagicMock(metadata=MagicMock(labels={"other": "owner"}))
    delete_configmap(mock_core_v1, namespace, name)
    mock_core_v1.read_namespaced_config_map.assert_called_once_with(name=name, namespace=namespace)
    mock_core_v1.delete_namespaced_config_map.assert_not_called()

    mock_core_v1.reset_mock()

    # Case 3: ConfigMap not found (404) -> delete is NOT called
    from kubernetes.client.rest import ApiException

    mock_core_v1.read_namespaced_config_map.side_effect = ApiException(status=404)
    delete_configmap(mock_core_v1, namespace, name)
    mock_core_v1.read_namespaced_config_map.assert_called_once_with(name=name, namespace=namespace)
    mock_core_v1.delete_namespaced_config_map.assert_not_called()


def test_build_tolerations_with_tolerations(kubernetes_execution_profile_config):
    """Test building tolerations from configuration."""
    tolerations = build_tolerations(kubernetes_execution_profile_config.tolerations)

    assert tolerations is not None
    assert len(tolerations) == 2

    # Check first toleration
    assert tolerations[0].key == "nvidia.com/gpu"
    assert tolerations[0].operator == "Equal"
    assert tolerations[0].value == "true"
    assert tolerations[0].effect == "NoSchedule"

    # Check second toleration
    assert tolerations[1].key == "node-type"
    assert tolerations[1].operator == "Equal"
    assert tolerations[1].value == "gpu"
    assert tolerations[1].effect == "NoSchedule"


def test_build_tolerations_without_tolerations():
    """Test building tolerations when none are configured."""
    profile = KubernetesJobExecutionProfileConfig(namespace="test", storage=DEFAULT_STORAGE)
    tolerations = build_tolerations(profile.tolerations)

    assert tolerations == []


def test_build_affinity_with_node_affinity(kubernetes_execution_profile_config):
    """Test building affinity from configuration."""
    affinity = build_affinity(kubernetes_execution_profile_config.affinity)

    assert affinity is not None
    assert affinity.node_affinity is not None
    assert affinity.node_affinity.required_during_scheduling_ignored_during_execution is not None

    # Check node selector terms
    node_selector = affinity.node_affinity.required_during_scheduling_ignored_during_execution
    assert len(node_selector.node_selector_terms) == 1

    term = node_selector.node_selector_terms[0]
    assert len(term.match_expressions) == 2

    # Check first expression
    expr1 = term.match_expressions[0]
    assert expr1.key == "kubernetes.io/arch"
    assert expr1.operator == "In"
    assert expr1.values == ["amd64"]

    # Check second expression
    expr2 = term.match_expressions[1]
    assert expr2.key == "node.kubernetes.io/instance-type"
    assert expr2.operator == "In"
    assert expr2.values == ["p3.2xlarge", "p3.8xlarge"]


def test_build_security_context():
    """Test building pod security context from configuration."""
    profile = KubernetesJobExecutionProfileConfig(namespace="test", storage=DEFAULT_STORAGE)
    security_context = build_pod_security_context(profile.pod_security_context)

    assert security_context is None


def test_build_security_context_with_values():
    """Test building pod security context with specific values."""
    profile = KubernetesJobExecutionProfileConfig(
        namespace="test",
        pod_security_context={
            "runAsNonRoot": True,
            "runAsUser": 2000,
            "fsGroup": 3000,
        },
        storage=DEFAULT_STORAGE,
    )
    security_context = build_pod_security_context(profile.pod_security_context)

    assert security_context is not None
    assert security_context.run_as_non_root is True
    assert security_context.run_as_user == 2000
    assert security_context.fs_group == 3000


def test_cleanup_job_persistent_storage_applies_pod_security_context():
    """Cleanup job pods use the same pod security context as workload jobs (e.g. NFS ownership)."""
    batch_v1 = MagicMock()
    cleanup_job_persistent_storage(
        namespace="ns",
        batch_v1=batch_v1,
        pvc_name="pvc",
        workspace="ws",
        storage_key="jid",
        job_id="platform-job-owner",
        step_name="step",
        permissions_image="perm:img",
        execution_backend="kubernetes_job",
        execution_profile="default",
        job_metadata=KubernetesObjectMetadata(),
        pod_metadata=KubernetesObjectMetadata(),
        pod_security_context={"runAsUser": 2000, "fsGroup": 3000, "runAsNonRoot": True},
    )
    batch_v1.create_namespaced_job.assert_called_once()
    body = batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert body.spec.ttl_seconds_after_finished == 300
    for metadata in (body.metadata, body.spec.template.metadata):
        assert "nhx.nvidia.com/storage-key" not in metadata.labels
        assert metadata.labels[OWNER_ID_LABEL] == "platform-job-owner"
        assert JOB_ID_LABEL not in metadata.labels
    resources = body.spec.template.spec.containers[0].resources
    assert resources.requests == {"cpu": "50m", "memory": "64Mi"}
    assert resources.limits == {"cpu": "500m", "memory": "256Mi"}
    sc = body.spec.template.spec.security_context
    assert sc is not None
    assert sc.run_as_user == 2000
    assert sc.fs_group == 3000
    assert sc.run_as_non_root is True
    assert body.metadata.name == _storage_cleanup_job_name("pvc", "ws", "jid")


@pytest.mark.parametrize("workload_labels", [{OWNER_ID_LABEL: "platform-job-owner"}, {JOB_ID_LABEL: "jid"}])
def test_cleanup_workload_uses_the_owner_id_when_available(workload_labels):
    batch_v1 = MagicMock()
    cleanup_workload_persistent_storage(
        namespace="ns",
        batch_v1=batch_v1,
        pvc_name="pvc",
        workspace="ws",
        storage_key="jid",
        workload_labels=workload_labels,
        step_name="step",
        permissions_image="perm:img",
        execution_backend="kubernetes_job",
        execution_profile="default",
        job_metadata=KubernetesObjectMetadata(),
        pod_metadata=KubernetesObjectMetadata(),
    )
    body = batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert body.spec.template.spec.security_context is None

    assert body.metadata.labels.get(OWNER_ID_LABEL) == workload_labels.get(OWNER_ID_LABEL)
    assert JOB_ID_LABEL not in body.metadata.labels


def _reclaim_storage(batch_v1: MagicMock, *, job_id: str = "platform-job-owner") -> bool:
    return reclaim_job_persistent_storage(
        namespace="ns",
        batch_v1=batch_v1,
        pvc_name="pvc",
        workspace="ws",
        storage_key="jid",
        job_id=job_id,
        permissions_image="perm:img",
        execution_backend="kubernetes_job",
        execution_profile="default",
        job_metadata=KubernetesObjectMetadata(),
        pod_metadata=KubernetesObjectMetadata(),
    )


def _cleanup_job(name: str, finished: str | None = None, *, pvc_name: str = "pvc") -> client.V1Job:
    conditions = [client.V1JobCondition(type=finished, status="True")] if finished else None
    return client.V1Job(
        metadata=client.V1ObjectMeta(name=name),
        status=client.V1JobStatus(conditions=conditions),
        spec=client.V1JobSpec(
            template=client.V1PodTemplateSpec(
                spec=client.V1PodSpec(
                    containers=[],
                    volumes=[
                        client.V1Volume(
                            name="job-storage",
                            persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(claim_name=pvc_name),
                        )
                    ],
                )
            )
        ),
    )


def _cleanup_jobs(batch_v1: MagicMock, *jobs: client.V1Job) -> None:
    current = {
        job.metadata.name: job
        for job in jobs
        if (job.metadata.labels or {}).get(JOB_TYPE_LABEL) == JOB_TYPE_STORAGE_CLEANUP
    }
    batch_v1.list_namespaced_job.return_value = SimpleNamespace(
        items=[job for job in jobs if job.metadata.name not in current]
    )

    def read(*, name, namespace):
        if name not in current:
            raise ApiException(status=404)
        return current[name]

    batch_v1.read_namespaced_job.side_effect = read


def test_retention_labels_cleanup_with_the_immutable_job_id():
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1)
    owner = "platform-job-retained"

    assert not _reclaim_storage(batch_v1, job_id=owner)
    cleanup_job = batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert cleanup_job.metadata.labels[OWNER_ID_LABEL] == owner
    assert "nhx.nvidia.com/storage-key" not in cleanup_job.metadata.labels
    assert JOB_ID_LABEL not in cleanup_job.metadata.labels

    cleanup_job.status = client.V1JobStatus(conditions=[client.V1JobCondition(type="Complete", status="True")])
    _cleanup_jobs(batch_v1, cleanup_job)

    assert _reclaim_storage(batch_v1, job_id=owner)
    assert batch_v1.delete_namespaced_job.call_args.kwargs["name"] == cleanup_job.metadata.name


def test_storage_deletion_waits_for_legacy_cleanup():
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1, _cleanup_job("legacy-running"))
    assert not _reclaim_storage(batch_v1, job_id="platform-job-new")
    batch_v1.create_namespaced_job.assert_not_called()


@pytest.mark.parametrize("terminal_condition", ["Complete", "Failed"])
def test_storage_cleanup_retires_previous_owner_at_the_deterministic_name(terminal_condition):
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1)
    assert not _reclaim_storage(batch_v1, job_id="platform-job-old")
    previous = batch_v1.create_namespaced_job.call_args.kwargs["body"]
    previous.metadata.uid = "previous-cleanup-uid"
    batch_v1.create_namespaced_job.reset_mock()
    _cleanup_jobs(batch_v1, previous)

    assert not _reclaim_storage(batch_v1, job_id="platform-job-new")
    batch_v1.delete_namespaced_job.assert_not_called()
    batch_v1.create_namespaced_job.assert_not_called()

    previous.status = client.V1JobStatus(conditions=[client.V1JobCondition(type=terminal_condition, status="True")])
    assert not _reclaim_storage(batch_v1, job_id="platform-job-new")
    batch_v1.create_namespaced_job.assert_not_called()
    _, delete = batch_v1.delete_namespaced_job.call_args
    assert delete["name"] == previous.metadata.name
    assert delete["body"].preconditions.uid == previous.metadata.uid
    assert delete["body"].propagation_policy == "Foreground"

    previous.metadata.deletion_timestamp = datetime.datetime.now(datetime.timezone.utc)
    assert not _reclaim_storage(batch_v1, job_id="platform-job-new")
    batch_v1.delete_namespaced_job.assert_called_once()
    batch_v1.create_namespaced_job.assert_not_called()

    _cleanup_jobs(batch_v1)
    assert not _reclaim_storage(batch_v1, job_id="platform-job-new")
    batch_v1.create_namespaced_job.assert_called_once()
    replacement = batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert replacement.metadata.name == previous.metadata.name
    assert replacement.metadata.labels[OWNER_ID_LABEL] == "platform-job-new"


def test_cleanup_does_not_treat_another_pvcs_job_as_this_directory():
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1, _cleanup_job("other-pvc-cleanup", pvc_name="other-pvc"))

    cleanup_job_persistent_storage(
        namespace="ns",
        batch_v1=batch_v1,
        pvc_name="pvc",
        workspace="ws",
        storage_key="jid",
        job_id="platform-job-owner",
        step_name="step",
        permissions_image="perm:img",
        execution_backend="kubernetes_job",
        execution_profile="default",
        job_metadata=KubernetesObjectMetadata(),
        pod_metadata=KubernetesObjectMetadata(),
    )

    batch_v1.create_namespaced_job.assert_called_once()


def test_cleanup_keeps_the_job_another_caller_already_created():
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1)
    batch_v1.create_namespaced_job.side_effect = ApiException(status=409)

    cleanup_job_persistent_storage(
        namespace="ns",
        batch_v1=batch_v1,
        pvc_name="pvc",
        workspace="ws",
        storage_key="jid",
        job_id="platform-job-owner",
        step_name="other-step",
        permissions_image="perm:img",
        execution_backend="kubernetes_job",
        execution_profile="default",
        job_metadata=KubernetesObjectMetadata(),
        pod_metadata=KubernetesObjectMetadata(),
    )

    assert batch_v1.create_namespaced_job.call_args.kwargs["body"].metadata.name == _storage_cleanup_job_name(
        "pvc", "ws", "jid"
    )


def test_cleanup_job_name_is_a_short_hash_of_the_claim_and_folder():
    """A second PVC, or a workspace that would truncate to the same prefix, is a different Job."""
    shared = _storage_cleanup_job_name("pvc", "ws", "jid")
    assert shared == _storage_cleanup_job_name("pvc", "ws", "jid")
    assert shared != _storage_cleanup_job_name("other-pvc", "ws", "jid")
    long_workspace = "workspace-" + ("a" * 80)
    other_long_workspace = "workspace-" + ("b" * 80)
    assert _storage_cleanup_job_name("pvc", long_workspace, "job") != _storage_cleanup_job_name(
        "pvc", other_long_workspace, "job"
    )
    assert shared.startswith("cleanup-")
    assert len(shared) <= 63


def test_reclaim_finds_the_cleanup_job_another_profile_on_the_same_pvc_created():
    """The stable name ignores the profile, so a profile removed after creating the Job can't strand it."""
    batch_v1 = MagicMock()
    workloads: dict[str, client.V1Job] = {}

    def listed(*, namespace, label_selector):
        wanted = dict(item.split("=", 1) for item in label_selector.split(","))
        return SimpleNamespace(
            items=[
                job
                for job in workloads.values()
                if all(job.metadata.labels.get(key) == value for key, value in wanted.items())
            ]
        )

    def created(*, namespace, body):
        if body.metadata.name in workloads:
            raise ApiException(status=409)
        workloads[body.metadata.name] = body

    def read(*, name, namespace):
        if name not in workloads:
            raise ApiException(status=404)
        return workloads[name]

    batch_v1.list_namespaced_job.side_effect = listed
    batch_v1.read_namespaced_job.side_effect = read
    batch_v1.create_namespaced_job.side_effect = created
    batch_v1.delete_namespaced_job.side_effect = lambda *, name, **kwargs: workloads.pop(name)

    def reclaim(profile: str) -> bool:
        return reclaim_job_persistent_storage(
            namespace="ns",
            batch_v1=batch_v1,
            pvc_name="pvc",
            workspace="ws",
            storage_key="jid",
            job_id="platform-job-owner",
            permissions_image="perm:img",
            execution_backend="kubernetes_job",
            execution_profile=profile,
            job_metadata=KubernetesObjectMetadata(),
            pod_metadata=KubernetesObjectMetadata(),
        )

    assert reclaim("a") is False
    (job,) = workloads.values()
    job.status = client.V1JobStatus(conditions=[client.V1JobCondition(type="Complete", status="True")])

    assert reclaim("b") is True
    assert not workloads


def test_reclaim_starts_a_cleanup_job_and_reports_it_pending():
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1)

    assert _reclaim_storage(batch_v1) is False

    batch_v1.list_namespaced_job.assert_called_once()
    selector = dict(
        item.split("=", 1) for item in batch_v1.list_namespaced_job.call_args.kwargs["label_selector"].split(",")
    )
    assert selector[JOB_ID_LABEL] == "jid"
    assert selector[JOB_TYPE_LABEL] == JOB_TYPE_STORAGE_CLEANUP
    assert selector[JOB_WORKSPACE_ID_LABEL] == "ws"
    for key in (JOB_STEP_NAME_LABEL, JOB_EXECUTION_BACKEND_LABEL, JOB_EXECUTION_PROFILE_LABEL):
        assert key not in selector
    body = batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert body.metadata.labels[OWNER_ID_LABEL] == "platform-job-owner"
    assert JOB_ID_LABEL not in body.metadata.labels
    assert body.metadata.labels[JOB_EXECUTION_BACKEND_LABEL] == "kubernetes_job"
    assert body.metadata.labels[JOB_EXECUTION_PROFILE_LABEL] == "default"
    # Reclaim deletes the Job once it has seen it finish. A TTL could delete it before that.
    assert body.spec.ttl_seconds_after_finished is None
    assert body.spec.template.spec.containers[0].resources.limits == {"cpu": "500m", "memory": "256Mi"}


def test_reclaim_waits_for_a_running_cleanup_job():
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1, _cleanup_job("cleanup-1"))

    assert _reclaim_storage(batch_v1) is False

    batch_v1.create_namespaced_job.assert_not_called()
    batch_v1.delete_namespaced_job.assert_not_called()


def test_reclaim_reports_done_and_deletes_the_succeeded_cleanup_job():
    """A later reclaim of a job with the same name must run its own cleanup, not read this result."""
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1, _cleanup_job("cleanup-1", "Complete"))

    assert _reclaim_storage(batch_v1) is True

    assert batch_v1.delete_namespaced_job.call_args.kwargs["name"] == "cleanup-1"


def test_reclaim_waits_while_another_cleanup_job_runs():
    """The running one could still delete storage that a new job with the same name wrote."""
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1, _cleanup_job("cleanup-1", "Complete"), _cleanup_job("cleanup-2"))

    assert _reclaim_storage(batch_v1) is False

    assert [c.kwargs["name"] for c in batch_v1.delete_namespaced_job.call_args_list] == ["cleanup-1"]


@pytest.mark.parametrize("foreign_status", [None, "Complete", "Failed"])
def test_reclaim_does_not_consume_another_claims_cleanup(foreign_status):
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1, _cleanup_job("foreign-cleanup", foreign_status, pvc_name="other-pvc"))

    assert _reclaim_storage(batch_v1) is False

    batch_v1.delete_namespaced_job.assert_not_called()
    body = batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert body.spec.template.spec.volumes[0].persistent_volume_claim.claim_name == "pvc"


def test_reclaim_only_finishes_and_deletes_its_own_claims_cleanup():
    batch_v1 = MagicMock()
    _cleanup_jobs(
        batch_v1,
        _cleanup_job("own-cleanup", "Complete"),
        _cleanup_job("foreign-cleanup", pvc_name="other-pvc"),
    )

    assert _reclaim_storage(batch_v1) is True

    batch_v1.create_namespaced_job.assert_not_called()
    batch_v1.delete_namespaced_job.assert_called_once()
    assert batch_v1.delete_namespaced_job.call_args.kwargs["name"] == "own-cleanup"


def test_reclaim_raises_and_deletes_a_failed_cleanup_job():
    """The next call starts a new cleanup Job."""
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1, _cleanup_job("cleanup-1", "Failed"))

    with pytest.raises(JobStorageError):
        _reclaim_storage(batch_v1)

    assert batch_v1.delete_namespaced_job.call_args.kwargs["name"] == "cleanup-1"


def test_reclaim_raises_when_the_cleanup_job_cannot_be_created():
    batch_v1 = MagicMock()
    _cleanup_jobs(batch_v1)
    batch_v1.create_namespaced_job.side_effect = ApiException(status=403)

    with pytest.raises(ApiException):
        _reclaim_storage(batch_v1)


def test_build_affinity_without_affinity():
    """Test building affinity when none is configured."""
    profile = KubernetesJobExecutionProfileConfig(namespace="test", storage=DEFAULT_STORAGE)
    affinity = build_affinity(profile.affinity)

    assert affinity == client.V1Affinity()


def test_build_affinity_with_pod_anti_affinity():
    """Test building affinity with pod anti-affinity configuration."""
    profile = KubernetesJobExecutionProfileConfig(
        namespace="test",
        affinity={
            "podAntiAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "weight": 100,
                        "podAffinityTerm": {
                            "labelSelector": {
                                "matchExpressions": [{"key": "app", "operator": "In", "values": ["my-app"]}]
                            },
                            "topologyKey": "kubernetes.io/hostname",
                        },
                    }
                ]
            }
        },
        storage=DEFAULT_STORAGE,
    )

    affinity = build_affinity(profile.affinity)

    assert affinity is not None
    assert affinity.pod_anti_affinity is not None
    assert affinity.pod_anti_affinity.preferred_during_scheduling_ignored_during_execution is not None

    preferred_terms = affinity.pod_anti_affinity.preferred_during_scheduling_ignored_during_execution
    assert len(preferred_terms) == 1

    term = preferred_terms[0]
    assert term.weight == 100
    assert term.pod_affinity_term.topology_key == "kubernetes.io/hostname"
    assert term.pod_affinity_term.label_selector.match_expressions[0].key == "app"


def test_build_affinity_with_pod_affinity():
    """Test building affinity with pod affinity configuration."""
    profile = KubernetesJobExecutionProfileConfig(
        namespace="test",
        affinity={
            "podAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "labelSelector": {"matchLabels": {"app": "database"}},
                        "topologyKey": "topology.kubernetes.io/zone",
                    }
                ]
            }
        },
        storage=DEFAULT_STORAGE,
    )

    affinity = build_affinity(profile.affinity)

    assert affinity is not None
    assert affinity.pod_affinity is not None
    assert affinity.pod_affinity.required_during_scheduling_ignored_during_execution is not None

    required_terms = affinity.pod_affinity.required_during_scheduling_ignored_during_execution
    assert len(required_terms) == 1

    term = required_terms[0]
    assert term.topology_key == "topology.kubernetes.io/zone"
    assert term.label_selector.match_labels["app"] == "database"


def test_build_affinity_with_complex_configuration():
    """Test building affinity with complex multi-type configuration."""
    profile = KubernetesJobExecutionProfileConfig(
        namespace="test",
        affinity={
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {"matchExpressions": [{"key": "node-type", "operator": "In", "values": ["worker"]}]}
                    ]
                }
            },
            "podAntiAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "weight": 80,
                        "podAffinityTerm": {
                            "labelSelector": {
                                "matchExpressions": [{"key": "app", "operator": "In", "values": ["my-app"]}]
                            },
                            "topologyKey": "kubernetes.io/hostname",
                        },
                    }
                ]
            },
        },
        storage=DEFAULT_STORAGE,
    )

    affinity = build_affinity(profile.affinity)

    assert affinity is not None
    assert affinity.node_affinity is not None
    assert affinity.pod_anti_affinity is not None
    assert affinity.pod_affinity is None  # Not configured


def test_build_affinity_with_invalid_pod_affinity_structure():
    """Test that invalid pod affinity structure raises ValueError."""
    profile = KubernetesJobExecutionProfileConfig(
        namespace="test",
        affinity={"podAntiAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": "this should be a list"}},
        storage=DEFAULT_STORAGE,
    )

    with pytest.raises(ValueError, match="Invalid affinity configuration"):
        build_affinity(profile.affinity)


def test_build_affinity_with_missing_required_fields():
    """Test that missing required fields raise ValueError."""
    profile = KubernetesJobExecutionProfileConfig(
        namespace="test",
        affinity={
            "podAntiAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "labelSelector": {"matchLabels": {"app": "test"}}
                        # Missing required topologyKey
                    }
                ]
            }
        },
        storage=DEFAULT_STORAGE,
    )

    with pytest.raises(ValueError, match="Invalid affinity configuration"):
        build_affinity(profile.affinity)


def test_schedule_job_success(kubernetes_job, cpu_execution_provider, test_step_pending):
    """Test successful job scheduling."""
    # Mock successful job creation
    kubernetes_job._batch_v1.create_namespaced_job.return_value = MagicMock()

    # Schedule the job
    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    # Verify job creation was called
    kubernetes_job._batch_v1.create_namespaced_job.assert_called_once()
    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args

    # Check namespace
    assert call_args.kwargs["namespace"] == "test-namespace"

    # Check job object
    job_body = call_args.kwargs["body"]
    assert job_body.api_version == "batch/v1"
    assert job_body.kind == "Job"

    # Check metadata
    assert "test-step-id" in job_body.metadata.name
    # Labels required by cleanup_steps to identify and process the job
    assert job_body.metadata.labels[JOB_ID_LABEL] == "test-job-id"
    assert job_body.metadata.labels[JOB_STEP_NAME_LABEL] == "test-step"
    assert job_body.metadata.labels[JOB_WORKSPACE_ID_LABEL] == "default"
    assert job_body.metadata.labels[JOB_STEP_ID_LABEL] == "test-step-id"
    assert job_body.metadata.labels["app"] == "nemo-job"
    assert job_body.metadata.labels["owner"] == "alpha"  # From execution profile
    assert job_body.metadata.labels[JOB_EXECUTION_BACKEND_LABEL] == "kubernetes_job"
    assert job_body.metadata.labels[JOB_EXECUTION_PROFILE_LABEL] == "default"
    assert job_body.metadata.annotations["example.com/annotation"] == "bravo"  # From execution profile

    # Check job spec
    assert job_body.spec.backoff_limit == 0
    assert job_body.spec.ttl_seconds_after_finished == 300

    # Check pod template
    pod_template = job_body.spec.template
    pod_metadata = job_body.spec.template.metadata
    pod_spec = pod_template.spec

    # Check pod metadata
    assert pod_metadata is not None
    assert pod_metadata.labels is not None
    assert pod_metadata.labels[JOB_ID_LABEL] == "test-job-id"
    assert pod_metadata.labels[JOB_STEP_NAME_LABEL] == "test-step"
    assert pod_metadata.labels[JOB_WORKSPACE_ID_LABEL] == "default"
    assert pod_metadata.labels["app"] == "nemo-job"
    assert pod_metadata.labels["foo"] == "bar"  # From execution profile
    assert pod_metadata.labels[JOB_EXECUTION_BACKEND_LABEL] == "kubernetes_job"
    assert pod_metadata.labels[JOB_EXECUTION_PROFILE_LABEL] == "default"
    assert pod_metadata.annotations is not None
    assert pod_metadata.annotations["example.com/annotation"] == "value"  # From execution

    # Check basic pod settings
    assert pod_spec.restart_policy == "Never"
    assert pod_spec.active_deadline_seconds == 86400
    assert pod_spec.service_account_name == "default"

    # Check tolerations
    assert pod_spec.tolerations is not None
    assert len(pod_spec.tolerations) == 2
    assert pod_spec.tolerations[0].key == "nvidia.com/gpu"

    # Check node selector
    assert pod_spec.node_selector is not None
    assert pod_spec.node_selector["accelerator"] == "nvidia-tesla-v100"
    assert pod_spec.node_selector["node-type"] == "gpu"

    # Check affinity
    assert pod_spec.affinity is not None
    assert pod_spec.affinity.node_affinity is not None

    # Check containers
    assert len(pod_spec.containers) == 1
    main_container = pod_spec.containers[0]
    assert main_container.name == "nemo-job-task"
    assert main_container.image == "nvidia/cuda:11.8-runtime-ubuntu20.04"

    # Check environment variables
    env_vars = {env.name: env.value for env in main_container.env}
    assert "ENV_VAR" in env_vars
    assert env_vars["ENV_VAR"] == "test_value"
    assert env_vars[NEMO_JOB_FILESET_ENVVAR] == "test-logs-fileset"
    assert env_vars["NEMO_JOB_UID"] == "platform-job-test-uid"
    assert env_vars[PERSISTENT_JOB_STORAGE_PATH_ENVVAR] == "/var/test"
    assert env_vars[EPHEMERAL_TASK_STORAGE_PATH_ENVVAR] == "/var/tmp"
    assert "NHX_BASE_URL" in env_vars

    # Ensure that config warnings are disabled
    assert env_vars["NHX_CONFIG_WARNINGS_DISABLED"] == "1"


def test_created_step_does_not_ttl_before_backend_acceptance(kubernetes_job, cpu_execution_provider, test_step_pending):
    """CREATED age should not fail a step before the Kubernetes backend accepts it."""
    kubernetes_job._batch_v1.create_namespaced_job.return_value = MagicMock()
    ttl_seconds = kubernetes_job._execution_profile_config.ttl_seconds_before_active
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_step_pending.created_at = old_timestamp
    test_step_pending.updated_at = old_timestamp
    test_step_pending.status = HelixJobStatus.CREATED

    update = kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    assert update.status == HelixJobStatus.PENDING
    kubernetes_job._batch_v1.create_namespaced_job.assert_called_once()


@pytest.mark.parametrize("task_io_endpoint", [None, "http://collector.example:4318/v1/logs"])
def test_kubernetes_job_profile_environment_applied(
    mock_nemo_client,
    kubernetes_client_mock,
    kubernetes_execution_profile_config,
    mock_platform_config,
    cpu_execution_provider,
    test_step_pending,
    task_io_endpoint,
):
    """Profile environment (e.g. HOME=/tmp) is applied to scheduled job pod containers."""
    profile_config = KubernetesJobExecutionProfileConfig(
        **{
            **kubernetes_execution_profile_config.model_dump(),
            "env": {"HOME": "/tmp"},
            "task_io_otlp_logs_endpoint": task_io_endpoint,
        }
    )
    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.common.load_incluster_config"),
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.common.get_platform_config",
            return_value=mock_platform_config,
        ),
    ):
        backend = CPUKubernetesJobBackend(mock_nemo_client, profile_config, profile_name="default")
        backend._batch_v1 = kubernetes_client_mock["batch_v1"]
        backend._core_v1 = kubernetes_client_mock["core_v1"]

    backend._batch_v1.create_namespaced_job.return_value = MagicMock()
    backend.schedule(cpu_execution_provider, test_step_pending)

    call_args = backend._batch_v1.create_namespaced_job.call_args
    job_body = call_args.kwargs["body"]
    main_container = job_body.spec.template.spec.containers[0]
    env_vars = {env.name: env.value for env in main_container.env}
    assert env_vars.get("HOME") == "/tmp"
    assert env_vars.get("ENV_VAR") == "test_value"
    assert [
        env.value for env in main_container.env if env.name == NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR
    ] == [task_io_endpoint or ""]


@pytest.fixture
def deployment_otel_settings(monkeypatch: pytest.MonkeyPatch) -> OTELSettings:
    defaults = OTELSettings.model_construct()
    for name in (
        "otel_logs_exporter",
        "otel_sdk_disabled",
        "otel_python_log_auto_instrumentation",
        "otel_exporter_otlp_endpoint",
        "otel_exporter_otlp_protocol",
        "otel_exporter_otlp_insecure",
        "otel_exporter_otlp_logs_endpoint",
        "otel_exporter_otlp_logs_protocol",
    ):
        monkeypatch.setattr(otel_settings, name, getattr(defaults, name))
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_INSECURE", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_LOGS_INSECURE", raising=False)
    return otel_settings


@pytest.mark.parametrize(
    ("settings_overrides", "expected_endpoint", "expected_protocol", "expected_insecure"),
    [
        pytest.param(None, None, None, None, id="default"),
        pytest.param({"otel_logs_exporter": "none"}, None, None, None, id="exporter-none"),
        pytest.param({"otel_sdk_disabled": True}, None, None, None, id="sdk-disabled"),
        pytest.param({"otel_python_log_auto_instrumentation": False}, None, None, None, id="python-handler-disabled"),
        pytest.param(
            {"otel_exporter_otlp_logs_endpoint": "https://user@collector.example:4318/v1/logs"},
            None,
            None,
            None,
            id="userinfo",
        ),
        pytest.param(
            {"otel_exporter_otlp_endpoint": "https://collector.example:4318/otlp?key=example"},
            None,
            None,
            None,
            id="query",
        ),
        pytest.param(
            {"otel_exporter_otlp_logs_endpoint": "https://collector.example:4318/v1/logs#fragment"},
            None,
            None,
            None,
            id="fragment",
        ),
        pytest.param(
            {"otel_exporter_otlp_logs_endpoint": "https://collector.example:4318/$(CUSTOM_PATH)/v1/logs"},
            None,
            None,
            None,
            id="pod-env-expansion",
        ),
        pytest.param({}, "https://collector.example:4318/otlp/v1/logs", "http/protobuf", None, id="http-base"),
        pytest.param(
            {
                "otel_exporter_otlp_protocol": "grpc",
                "otel_exporter_otlp_logs_protocol": "http/protobuf",
                "otel_exporter_otlp_logs_endpoint": "https://logs.example:4318/custom/logs",
            },
            "https://logs.example:4318/custom/logs",
            "http/protobuf",
            None,
            id="logs-specific-http",
        ),
        pytest.param(
            {
                "otel_exporter_otlp_logs_protocol": "grpc",
                "otel_exporter_otlp_logs_endpoint": "collector.example:4317",
                "otel_exporter_otlp_insecure": True,
            },
            "collector.example:4317",
            "grpc",
            "true",
            id="grpc-insecure",
        ),
    ],
)
def test_kubernetes_job_inherits_deployment_log_export(
    kubernetes_job,
    cpu_execution_provider,
    test_step_pending,
    deployment_otel_settings,
    monkeypatch: pytest.MonkeyPatch,
    settings_overrides: dict[str, str | bool] | None,
    expected_endpoint: str | None,
    expected_protocol: str | None,
    expected_insecure: str | None,
):
    if settings_overrides is not None:
        deployment_otel_settings.otel_logs_exporter = "otlp"
        deployment_otel_settings.otel_exporter_otlp_protocol = "http/protobuf"
        deployment_otel_settings.otel_exporter_otlp_endpoint = "https://collector.example:4318/otlp/"
        for name, value in settings_overrides.items():
            setattr(deployment_otel_settings, name, value)
        if deployment_otel_settings.otel_exporter_otlp_insecure:
            monkeypatch.setenv("OTEL_EXPORTER_OTLP_INSECURE", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "X-Controller=general")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "X-Controller=logs")
    traces_endpoint = "https://workload.example:4318/v1/traces"
    test_step_pending.step_spec.environment.append(
        HelixJobEnvironmentVariable(name="OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", value=traces_endpoint)
    )

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    pod = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"].spec.template.spec
    env = pod.containers[0].env
    env_by_name = {var.name: var.value for var in env}
    application_defaults = env_by_name[NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR]
    log_transport = {
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": expected_endpoint,
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": expected_protocol,
        "OTEL_EXPORTER_OTLP_LOGS_INSECURE": expected_insecure,
    }
    assert not set(env_by_name) & log_transport.keys()
    if expected_endpoint:
        assert "OTEL_LOGS_EXPORTER" not in env_by_name
        assert json.loads(application_defaults) == {
            "OTEL_LOGS_EXPORTER": "otlp",
            **{name: value for name, value in log_transport.items() if value is not None},
        }
    else:
        assert env_by_name["OTEL_LOGS_EXPORTER"] == "none"
        assert application_defaults == ""

    uid_sources = [var.value_from.field_ref.field_path for var in env if var.name == "NHX_K8S_POD_UID"]
    assert uid_sources == (["metadata.uid"] if expected_endpoint else [])
    assert env_by_name["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == traces_endpoint
    assert all(env_by_name[name] == "" for name in JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS)
    assert not set(env_by_name) & {
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_INSECURE",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
    }
    assert env_by_name[NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR].endswith(
        "/apis/files/v2/workspaces/default/filesets/test-logs-fileset/otlp/v1/logs"
    )


@pytest.mark.parametrize(
    ("overrides", "expected_endpoint", "expected_protocol", "expected_application_defaults"),
    [
        pytest.param({}, "https://collector.example:4318/parent/v1/logs", "http/protobuf", None, id="http"),
        pytest.param(
            {
                "otel_exporter_otlp_logs_endpoint": "collector.example:4317",
                "otel_exporter_otlp_logs_protocol": "grpc",
            },
            "collector.example:4317",
            "grpc",
            None,
            id="grpc-logs-override",
        ),
        pytest.param({"otel_logs_exporter": "none"}, "", "", None, id="exporter-none"),
        pytest.param({"otel_sdk_disabled": True}, "", "", None, id="sdk-disabled"),
        pytest.param(
            {"otel_exporter_otlp_endpoint": None},
            "",
            "",
            {
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf",
                "OTEL_EXPORTER_OTLP_LOGS_INSECURE": "FALSE",
            },
            id="no-endpoint",
        ),
        pytest.param(
            {"otel_exporter_otlp_protocol": "http/json"},
            "",
            "",
            {
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://collector.example:4318/parent/",
                "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
                "OTEL_EXPORTER_OTLP_LOGS_INSECURE": "FALSE",
            },
            id="unrecognized-protocol",
        ),
        pytest.param(
            {"otel_exporter_otlp_logs_endpoint": "https://user@collector.example:4318/v1/logs"},
            "",
            "",
            None,
            id="userinfo",
        ),
        pytest.param(
            {"otel_exporter_otlp_logs_endpoint": "https://collector.example:4318/v1/logs?key=example"},
            "",
            "",
            None,
            id="query",
        ),
        pytest.param(
            {"otel_exporter_otlp_logs_endpoint": "https://collector.example:4318/v1/logs#fragment"},
            "",
            "",
            None,
            id="fragment",
        ),
    ],
)
def test_kubernetes_console_log_export_uses_launcher_and_preserves_files(
    kubernetes_job,
    cpu_execution_provider,
    test_step_pending,
    deployment_otel_settings,
    monkeypatch,
    overrides,
    expected_endpoint,
    expected_protocol,
    expected_application_defaults,
):
    kubernetes_job._execution_profile_config.env[NHX_JOB_LOG_SOURCE_ENVVAR] = "console"
    deployment_otel_settings.otel_logs_exporter = "otlp"
    deployment_otel_settings.otel_exporter_otlp_endpoint = "https://collector.example:4318/parent/"
    deployment_otel_settings.otel_exporter_otlp_protocol = "http/protobuf"
    # The launcher is independent of the Python SDK handler.
    deployment_otel_settings.otel_python_log_auto_instrumentation = not expected_endpoint
    for name, value in overrides.items():
        setattr(deployment_otel_settings, name, value)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_INSECURE", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_INSECURE", "FALSE")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=collector-credential")
    test_step_pending.step_spec.environment.append(
        HelixJobEnvironmentVariable(name="OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", value="http://traces.example:4317")
    )

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    pod = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"].spec.template.spec
    env = {item.name: item for item in pod.containers[0].env}
    assert env[NHX_JOB_LOG_SOURCE_ENVVAR].value == ""
    assert env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"].value == "http://traces.example:4317"
    assert not set(env) & {
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
        "OTEL_EXPORTER_OTLP_LOGS_INSECURE",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
    }
    application_defaults = env[NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR].value
    if expected_application_defaults:
        assert json.loads(application_defaults) == expected_application_defaults
        assert "OTEL_LOGS_EXPORTER" not in env
        assert env["NHX_K8S_POD_UID"].value_from.field_ref.field_path == "metadata.uid"
    else:
        assert application_defaults == ""
        assert env["OTEL_LOGS_EXPORTER"].value == "none"
        assert "NHX_K8S_POD_UID" not in env
    assert env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_ENDPOINT_ENVVAR].value == expected_endpoint
    assert env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_PROTOCOL_ENVVAR].value == expected_protocol
    assert env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_INSECURE_ENVVAR].value == ("false" if expected_endpoint else "")
    pod_uid = env[NHX_JOB_LAUNCHER_CONSOLE_LOGS_POD_UID_ENVVAR]
    if expected_endpoint:
        assert pod_uid.value_from.field_ref.field_path == "metadata.uid"
    else:
        assert pod_uid.value == ""
    assert env[NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR].value.endswith(
        "/apis/files/v2/workspaces/default/filesets/test-logs-fileset/otlp/v1/logs"
    )


@pytest.mark.parametrize("console_export", [False, True], ids=["inherit", "console"])
@pytest.mark.parametrize(
    ("source", "name", "value"),
    [
        pytest.param("profile", "OTEL_EXPORTER_OTLP_ENDPOINT", "https://workload.example:4317", id="profile-endpoint"),
        pytest.param("profile", "OTEL_EXPORTER_OTLP_HEADERS", "X-Workload=example", id="profile-headers"),
        pytest.param("step", "OTEL_LOGS_EXPORTER", "otlp", id="step-exporter"),
        pytest.param("step", "OTEL_LOGS_EXPORTER", "none", id="step-opt-out"),
        pytest.param("step", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", "grpc", id="step-protocol"),
        pytest.param("step", "OTEL_EXPORTER_OTLP_INSECURE", "false", id="step-general-transport"),
        pytest.param("secret", "OTEL_EXPORTER_OTLP_LOGS_HEADERS", "export-headers", id="step-secret-headers"),
        pytest.param(
            "step",
            "OTEL_PYTHON_EXPORTER_OTLP_HTTP_LOGS_CREDENTIAL_PROVIDER",
            "job-provider",
            id="step-credential-provider",
        ),
    ],
)
def test_kubernetes_job_keeps_job_owned_log_export(
    kubernetes_job,
    cpu_execution_provider,
    test_step_pending,
    deployment_otel_settings,
    console_export: bool,
    source: str,
    name: str,
    value: str,
):
    if console_export:
        kubernetes_job._execution_profile_config.env[NHX_JOB_LOG_SOURCE_ENVVAR] = "console"
    deployment_otel_settings.otel_logs_exporter = "otlp"
    deployment_otel_settings.otel_exporter_otlp_logs_endpoint = "https://collector.example:4317"
    if source == "profile":
        kubernetes_job._execution_profile_config.env[name] = value
    elif source == "step":
        test_step_pending.step_spec.environment.append(HelixJobEnvironmentVariable(name=name, value=value))
    else:
        test_step_pending.step_spec.environment.append(
            HelixJobEnvironmentVariable(name=name, from_secret=HelixJobSecretEnvironmentVariableRef(name=value))
        )

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    pod = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"].spec.template.spec
    env = pod.containers[0].env
    assert [var.value for var in env if var.name == name] == ([] if source == "secret" else [value])
    env_by_name = {var.name: var.value for var in env}
    assert env_by_name[NHX_JOB_LAUNCHER_APPLICATION_LOG_ENVVAR] == ""
    assert all(env_by_name[key] == "" for key in JOB_LAUNCHER_CONSOLE_LOGS_ENVVARS)
    assert not set(env_by_name) & ({"OTEL_LOGS_EXPORTER", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"} - {name})
    assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in env_by_name
    assert "NHX_K8S_POD_UID" not in env_by_name
    if source == "secret":
        assert env_by_name["NEMO_JOB_SECRETS"] == f"{name}=default/{value}"
    assert env_by_name[NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR].endswith(
        "/apis/files/v2/workspaces/default/filesets/test-logs-fileset/otlp/v1/logs"
    )


def test_kubernetes_job_uses_service_discovery_urls_for_job_runtime(
    mock_nemo_client,
    kubernetes_client_mock,
    kubernetes_execution_profile_config,
    cpu_execution_provider,
    test_step_pending,
):
    """Job pods use routable service_discovery URLs instead of local in-process service URLs."""
    platform_config = HelixConfig(  # type: ignore[abstract]
        base_url="http://127.0.0.1:8080",
        services="jobs,files,models,secrets",
        service_discovery={
            "platform": "https://nemo-gateway:8080",
            "auth": "https://nemo-auth:8080",
        },
        loopback_address="nemo-gateway",
    )
    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.common.load_incluster_config"),
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.common.get_platform_config",
            return_value=platform_config,
        ),
    ):
        backend = CPUKubernetesJobBackend(
            mock_nemo_client,
            kubernetes_execution_profile_config,
            profile_name="default",
        )
        backend._batch_v1 = kubernetes_client_mock["batch_v1"]
        backend._core_v1 = kubernetes_client_mock["core_v1"]

        backend._batch_v1.create_namespaced_job.return_value = MagicMock()
        backend.schedule(cpu_execution_provider, test_step_pending)

        call_args = backend._batch_v1.create_namespaced_job.call_args
    job_body = call_args.kwargs["body"]
    main_container = job_body.spec.template.spec.containers[0]
    env_vars = {env.name: env.value for env in main_container.env}

    assert env_vars["NHX_BASE_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_AUTH_URL"] == "https://nemo-auth:8080"
    assert env_vars["NHX_JOBS_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_FILES_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_MODELS_URL"] == "https://nemo-gateway:8080"
    assert env_vars["NHX_SECRETS_URL"] == "https://nemo-gateway:8080"
    assert env_vars[NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR].startswith("https://nemo-gateway:8080/apis/files/")


def test_kubernetes_job_execution_profile_config_rejects_reserved_env_vars():
    """KubernetesJobExecutionProfileConfig raises when environment contains reserved names."""
    with pytest.raises(ValidationError) as exc_info:
        KubernetesJobExecutionProfileConfig(
            namespace="test",
            storage=DEFAULT_STORAGE,
            env={"NEMO_JOB_ID": "y"},
        )
    assert "NEMO_JOB_ID" in str(exc_info.value)
    assert "reserved" in str(exc_info.value).lower()


def test_kubernetes_job_rejects_reserved_step_auth_env_vars(kubernetes_job, cpu_execution_provider, test_step_pending):
    test_step_pending.step_spec.environment.append(
        HelixJobEnvironmentVariable(name="NEMO_WORKFLOW_TOKEN", value="token")
    )

    with pytest.raises(ValueError, match="NEMO_WORKFLOW_TOKEN"):
        kubernetes_job.schedule(cpu_execution_provider, test_step_pending)


@pytest.mark.parametrize(
    ("name", "from_secret", "match"),
    [
        ("NHX_PRINCIPAL", None, "NHX_PRINCIPAL"),
        ("NEMO_JOB_SECRETS", None, "NEMO_JOB_SECRETS"),
        (
            NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
            None,
            NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
        ),
        (
            NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
            HelixJobSecretEnvironmentVariableRef(name="b"),
            NHX_JOB_LAUNCHER_TASK_IO_OTLP_LOGS_ENDPOINT_ENVVAR,
        ),
        ('NHX_PRINCIPAL={"id":"service:jobs","x":"', None, "must not contain"),
        ("X=default/a,NHX_PRINCIPAL", HelixJobSecretEnvironmentVariableRef(name="b"), "must match"),
    ],
)
def test_kubernetes_job_rejects_platform_injected_and_malformed_step_env_names(
    kubernetes_job, cpu_execution_provider, test_step_pending, name, from_secret, match
):
    test_step_pending.step_spec.environment.append(
        HelixJobEnvironmentVariable(name=name, value=None if from_secret else "attacker", from_secret=from_secret)
    )

    with pytest.raises(ValueError, match=match):
        kubernetes_job.schedule(cpu_execution_provider, test_step_pending)


def test_kubernetes_job_injects_projected_workload_identity_token_when_exchange_enabled(
    kubernetes_job, cpu_execution_provider, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    kubernetes_job._execution_profile_config.workload_identity.token_expiration_seconds = 600
    kubernetes_job._execution_profile_config.workload_identity.token_audience = "test-audience"

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(kubernetes_job._workload_delegations, "ensure_for_target_after_initial_pod_wait"),
    ):
        kubernetes_job.schedule(cpu_execution_provider, test_step_pending_with_auth_context)

    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args
    job_body = call_args.kwargs["body"]
    pod_spec = job_body.spec.template.spec
    main_container = pod_spec.containers[0]

    env_vars = {env.name: env.value for env in main_container.env}
    assert env_vars[WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR] == WORKLOAD_IDENTITY_TOKEN_FILE_PATH
    assert NHX_PRINCIPAL_ENVVAR not in env_vars

    workload_identity_volume = next(
        volume for volume in pod_spec.volumes if volume.name == WORKLOAD_IDENTITY_VOLUME_NAME
    )
    projection = workload_identity_volume.projected.sources[0].service_account_token
    assert projection.path == "token"
    assert projection.expiration_seconds == 600
    assert projection.audience == "test-audience"

    mount = next(vm for vm in main_container.volume_mounts if vm.name == WORKLOAD_IDENTITY_VOLUME_NAME)
    assert mount.mount_path == WORKLOAD_IDENTITY_VOLUME_PATH
    assert mount.read_only is True


def test_kubernetes_job_waits_for_initial_pod_uid_workload_delegation(
    kubernetes_job, cpu_execution_provider, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    kubernetes_job._batch_v1.create_namespaced_job.return_value = MagicMock()
    kubernetes_job._execution_profile_config.workload_identity.token_audience = "test-audience"

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(
            kubernetes_job._workload_delegations,
            "ensure_for_target_after_initial_pod_wait",
            return_value=True,
        ) as ensure_delegation,
    ):
        update = kubernetes_job.schedule(cpu_execution_provider, test_step_pending_with_auth_context)

    assert update.status == HelixJobStatus.PENDING
    ensure_delegation.assert_called_once()
    step_arg, target_arg = ensure_delegation.call_args.args
    assert step_arg is test_step_pending_with_auth_context
    assert target_arg.namespace == "test-namespace"
    assert target_arg.name == name_for_step(test_step_pending_with_auth_context)
    assert target_arg.service_account_name == "default"


def test_kubernetes_job_does_not_mount_workload_identity_without_auth_context(
    kubernetes_job, cpu_execution_provider, test_step_pending, workload_exchange_auth_config
):
    with patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config):
        kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args
    job_body = call_args.kwargs["body"]
    pod_spec = job_body.spec.template.spec
    main_container = pod_spec.containers[0]

    env_vars = {env.name: env.value for env in main_container.env}
    assert WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR not in env_vars
    assert all(volume.name != WORKLOAD_IDENTITY_VOLUME_NAME for volume in pod_spec.volumes)
    assert all(mount.name != WORKLOAD_IDENTITY_VOLUME_NAME for mount in main_container.volume_mounts)


def test_schedule_job_with_args(kubernetes_job, cpu_execution_provider, test_step_pending):
    """Test job scheduling with custom args."""

    # Mock successful job creation
    kubernetes_job._batch_v1.create_namespaced_job.return_value = MagicMock()

    # Schedule the job
    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    # Get the created job
    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args
    job_body = call_args.kwargs["body"]
    main_container = job_body.spec.template.spec.containers[0]

    # Check args was set
    assert main_container.args == ["python", "-c", "print('Hello World')"]


def test_schedule_job_with_custom_service_account_name(kubernetes_job, cpu_execution_provider, test_step_pending):
    """Test that a custom service_account_name from config is set on the job pod spec."""
    kubernetes_job._execution_profile_config.service_account_name = "nhx-jobs-sa"
    kubernetes_job._batch_v1.create_namespaced_job.return_value = MagicMock()

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args
    job_body = call_args.kwargs["body"]
    pod_spec = job_body.spec.template.spec

    assert pod_spec.service_account_name == "nhx-jobs-sa"


def test_schedule_job_api_exception(kubernetes_job, cpu_execution_provider, test_step_pending):
    """Test job scheduling with API exception."""

    # Mock API exception
    kubernetes_job._batch_v1.create_namespaced_job.side_effect = ApiException("Test error")

    # Scheduling should raise the exception
    with pytest.raises(ApiException):
        kubernetes_job.schedule(cpu_execution_provider, test_step_pending)


def test_schedule_from_resuming_existing_job(kubernetes_job, cpu_execution_provider, test_step_resuming):
    """A job paused by the old suspend path is unsuspended instead of recreated."""
    existing = MagicMock()
    existing.spec.suspend = True
    kubernetes_job._batch_v1.read_namespaced_job.return_value = existing

    kubernetes_job.schedule(cpu_execution_provider, test_step_resuming)

    kubernetes_job._batch_v1.create_namespaced_job.assert_not_called()
    kubernetes_job._batch_v1.patch_namespaced_job.assert_called_once()
    assert kubernetes_job._batch_v1.patch_namespaced_job.call_args.kwargs["body"] == {"spec": {"suspend": False}}


def test_schedule_from_resuming_finished_job_is_replaced(kubernetes_job, cpu_execution_provider, test_step_resuming):
    """A finished Job is deleted, and the new same-name Job is created only once the old one is gone."""
    existing = MagicMock()
    existing.spec.suspend = False
    existing.metadata.deletion_timestamp = None
    kubernetes_job._batch_v1.read_namespaced_job.return_value = existing

    with patch.object(kubernetes_job, "terminate_job") as terminate:
        with pytest.raises(SchedulingDeferred):
            kubernetes_job.schedule(cpu_execution_provider, test_step_resuming)
        terminate.assert_called_once_with(existing)

        # Foreground deletion is still running. Do not delete again, and do not create yet.
        existing.metadata.deletion_timestamp = datetime.datetime.now(datetime.timezone.utc)
        with pytest.raises(SchedulingDeferred):
            kubernetes_job.schedule(cpu_execution_provider, test_step_resuming)
        terminate.assert_called_once_with(existing)
        kubernetes_job._batch_v1.create_namespaced_job.assert_not_called()

        # The old Job is gone, so the new one is created.
        kubernetes_job._batch_v1.read_namespaced_job.side_effect = ApiException(status=404)
        kubernetes_job.schedule(cpu_execution_provider, test_step_resuming)

    kubernetes_job._batch_v1.create_namespaced_job.assert_called_once()


def test_schedule_from_resuming_defers_when_the_previous_job_lookup_fails(
    kubernetes_job, cpu_execution_provider, test_step_resuming
):
    """A failed lookup is retried on a later tick instead of failing the step or creating a second Job."""
    kubernetes_job._batch_v1.read_namespaced_job.side_effect = ApiException(status=500)

    with pytest.raises(SchedulingDeferred):
        kubernetes_job.schedule(cpu_execution_provider, test_step_resuming)

    kubernetes_job._batch_v1.create_namespaced_job.assert_not_called()


def test_schedule_from_resuming_no_existing_job(kubernetes_job, cpu_execution_provider, test_step_resuming):
    """Test scheduling when resuming but no existing job is found."""
    # Mock existing job not found
    kubernetes_job._batch_v1.read_namespaced_job.side_effect = ApiException(status=404)

    # Schedule the job
    kubernetes_job.schedule(cpu_execution_provider, test_step_resuming)

    # Verify job creation was called
    kubernetes_job._batch_v1.create_namespaced_job.assert_called_once()


def test_sync_job_active(kubernetes_job, test_step_pending):
    """Test syncing an active job."""
    # Mock active job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = 1
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock pod status to return running pods
    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={},
                completed=set(),
                active={"test-container"},
                waiting={},
                phase="Running",
            )
        ]
        # Sync the job
        job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.ACTIVE


def test_sync_job_completed(kubernetes_job, test_step_pending):
    """Test syncing a completed job."""
    # Mock completed job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = 1
    mock_job_status.failed = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Sync the job
    job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.COMPLETED


def test_sync_job_pausing(kubernetes_job, test_step_pending):
    """Test syncing a pausing job."""
    # Mock pausing job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = True

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = 1
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock pod status to return running pods (still terminating)
    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={},
                completed=set(),
                active={"test-container"},
                waiting={},
                phase="Running",
            )
        ]
        # Sync the job
        job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.PAUSING


def test_sync_job_paused(kubernetes_job, test_step_pending):
    """Test syncing a paused job."""
    # Mock paused job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = True

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock pod status to return no running pods (paused)
    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = []
        # Sync the job
        job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.PAUSED


def test_sync_job_active_to_paused_to_resumed(kubernetes_job, test_step_active, test_step_pausing, test_step_pending):
    """Test syncing a job that was paused and then resumed."""
    # Mock resumed job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = True  # Job is suspended so the active step should now be pausing

    mock_job_status = MagicMock()
    mock_job_status.active = 1
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock pod status to return running pods (still active)
    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={},
                completed=set(),
                active={"test-container"},
                waiting={},
                phase="Running",
            )
        ]
        # Sync the job
        job_update = kubernetes_job.sync(test_step_active)

    assert job_update.status == HelixJobStatus.PAUSING

    # Exit 75 while pausing deletes the Job and reports paused. suspend is ignored.
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = 1
    mock_job_status.completion_time = None
    mock_job.spec.suspend = False
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job
    pausing_step = _cooperative_pausing_step(test_step_pausing)

    with (
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels",
            return_value=[_terminated_task_pod(75)],
        ),
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        job_update = kubernetes_job.sync(pausing_step)
    assert job_update.status == HelixJobStatus.PAUSED
    terminate.assert_called_once_with(mock_job)

    # The paused Job was deleted. The resumed Job is a new object that has not failed.
    mock_job_status.failed = None
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.completion_time = None
    mock_job_spec.suspend = False
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock pod status to return pending pods (resuming)
    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={},
                completed=set(),
                active=set(),
                waiting={"test-container": "ContainerCreating"},
                phase="Pending",
            )
        ]
        # Sync the job again, it should now be in pending state
        job_update = kubernetes_job.sync(test_step_pending)
    assert job_update.status == HelixJobStatus.PENDING


def test_sync_job_paused_with_errored_pods_from_sigterm(kubernetes_job, test_step_pending):
    """Test that a suspended job with errored pods (killed by SIGTERM) reports PAUSED, not ERROR.

    When K8s suspends a Job it sends SIGTERM to running pods. The terminated pods
    show up with errors (non-zero exit code). The reconciler must recognise this as
    a normal part of suspension and return PAUSED rather than ERROR.

    Regression test.
    """
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = True

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Pod was killed by SIGTERM during suspension — has errors but no running containers
    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={"test-container": 137},
                completed=set(),
                active=set(),
                waiting={},
                phase="Failed",
            )
        ]
        job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.PAUSED


def test_sync_job_paused_ignores_task_errors_from_suspend(kubernetes_job, test_step_pending):
    """Task-level pod errors observed during suspension must not override PAUSED."""
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = True

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks") as mock_update_all_tasks,
    ):
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={"test-container": 137},
                completed=set(),
                active=set(),
                waiting={},
                phase="Failed",
            )
        ]
        mock_update_all_tasks.return_value = True

        job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.PAUSED


def test_sync_job_pausing_with_errored_pods_from_sigterm(kubernetes_job, test_step_pending):
    """Test that a suspended job with both running and errored pods reports PAUSING, not ERROR.

    During suspension, some pods may already be terminated (errored) while others
    are still running. The reconciler should report PAUSING.

    Regression test.
    """
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = True

    mock_job_status = MagicMock()
    mock_job_status.active = 1
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task-1",
                name="test-pod-1",
                errors={"test-container": 137},
                completed=set(),
                active=set(),
                waiting={},
                phase="Failed",
            ),
            PodStatus(
                task_id="test-task-2",
                name="test-pod-2",
                errors={},
                completed=set(),
                active={"test-container"},
                waiting={},
                phase="Running",
            ),
        ]
        job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.PAUSING


def _cooperative_pausing_step(step, *, requested_ago_seconds: int = 0, deadline_seconds: int = 3600):
    pausing = step.model_copy(deep=True)
    pausing.status = HelixJobStatus.PAUSING
    requested_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=requested_ago_seconds)
    pausing.status_details = {"pause_requested_at": requested_at.isoformat()}
    pausing.step_spec.lifecycle = StepLifecycle(pause_deadline_seconds=deadline_seconds)
    return pausing


def _running_pause_job():
    job = MagicMock()
    job.spec.suspend = False
    job.status.active = 1
    job.status.failed = None
    job.status.succeeded = None
    job.status.completion_time = None
    job.status.conditions = None
    job.metadata.namespace = "default"
    job.metadata.name = "test-job"
    return job


def test_sync_pausing_does_not_suspend_a_running_job(kubernetes_job, test_step_pausing):
    step = _cooperative_pausing_step(test_step_pausing)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = _running_pause_job()

    with (
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status",
            return_value=[
                PodStatus(
                    task_id="test-task",
                    name="test-pod",
                    errors={},
                    completed=set(),
                    active={"test-container"},
                    waiting={},
                    phase="Running",
                )
            ],
        ),
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels", return_value=[]),
    ):
        update = kubernetes_job.sync(step)

    assert update.status == HelixJobStatus.PAUSING
    kubernetes_job._batch_v1.patch_namespaced_job.assert_not_called()
    kubernetes_job._batch_v1.delete_namespaced_job.assert_not_called()


def test_sync_pausing_deadline_deletes_job_and_returns_error(kubernetes_job, test_step_pausing):
    step = _cooperative_pausing_step(test_step_pausing, requested_ago_seconds=120, deadline_seconds=30)
    job = _running_pause_job()
    kubernetes_job._batch_v1.read_namespaced_job.return_value = job

    with patch.object(kubernetes_job, "terminate_job") as terminate:
        update = kubernetes_job.sync(step)

    assert update.status == HelixJobStatus.ERROR
    assert update.error_details["message"] == "Pause deadline exceeded"
    terminate.assert_called_once_with(job)


def _terminated_task_pod(exit_code: int, finished_at: datetime.datetime | None = None) -> client.V1Pod:
    pod = _task_pod("uid-1", exit_code)
    task = pod.status.container_statuses[0]
    task.state.terminated.finished_at = finished_at
    task.image_id = "sha256:training"
    return pod


@pytest.mark.parametrize(
    "exit_code,expected",
    [(75, HelixJobStatus.PAUSED), (0, HelixJobStatus.COMPLETED), (1, HelixJobStatus.ERROR)],
)
def test_sync_pausing_exit_uses_exit_code(kubernetes_job, test_step_pausing, exit_code, expected):
    step = _cooperative_pausing_step(test_step_pausing)
    job = _running_pause_job()
    job.status.failed = 1 if exit_code != 0 else None
    job.status.succeeded = 1 if exit_code == 0 else None
    kubernetes_job._batch_v1.read_namespaced_job.return_value = job

    with (
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels",
            return_value=[_terminated_task_pod(exit_code)],
        ),
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        update = kubernetes_job.sync(step)

    assert update.status == expected
    if expected == HelixJobStatus.PAUSED:
        terminate.assert_called_once_with(job)
    else:
        terminate.assert_not_called()


def _task_pod(uid: str, exit_code: int | None) -> client.V1Pod:
    """A pod whose task container is running (exit_code None) or exited with exit_code."""
    state = (
        client.V1ContainerState(running=client.V1ContainerStateRunning())
        if exit_code is None
        else client.V1ContainerState(terminated=client.V1ContainerStateTerminated(exit_code=exit_code))
    )
    phase = "Running" if exit_code is None else "Succeeded" if exit_code == 0 else "Failed"
    container = client.V1ContainerStatus(
        image="test-image", image_id="test-image-id", name="nemo-job-task", ready=False, restart_count=0, state=state
    )
    return client.V1Pod(
        metadata=client.V1ObjectMeta(name=f"pod-{uid}", namespace="test-namespace", uid=uid),
        status=client.V1PodStatus(phase=phase, container_statuses=[container]),
    )


@pytest.mark.parametrize(
    "exit_code,expected",
    [(75, HelixJobStatus.PAUSED), (0, HelixJobStatus.COMPLETED), (1, HelixJobStatus.ERROR)],
)
def test_sync_pausing_exit_gives_the_task_the_pause_outcome(
    kubernetes_job, mock_jobs_client, test_step_pausing, exit_code, expected
):
    """A pod that exits 75 ends Failed, but its task records the pause, not an error."""
    step = _cooperative_pausing_step(test_step_pausing)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = _running_pause_job()
    pod = _task_pod("uid-1", exit_code)
    kubernetes_job._core_v1.read_namespaced_pod.return_value = pod

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels", return_value=[pod]),
        patch.object(kubernetes_job, "terminate_job"),
    ):
        update = kubernetes_job.sync(step)

    task_update = mock_jobs_client.update_attempt_step_task.call_args.kwargs
    assert task_update["name"] == "task-uid-1"
    assert task_update["attempt"] == step.attempt_id
    assert task_update["body"].status == update.status == expected
    assert task_update["body"].error_details == (update.error_details or {})
    assert bool(task_update["body"].error_stack) == (expected == HelixJobStatus.ERROR)


def test_sync_pausing_deadline_fails_the_task(kubernetes_job, mock_jobs_client, test_step_pausing):
    """The deadline fails a still-running pod's task as well as the step."""
    step = _cooperative_pausing_step(test_step_pausing, requested_ago_seconds=120, deadline_seconds=30)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = _running_pause_job()
    pod = _task_pod("uid-1", None)
    kubernetes_job._core_v1.read_namespaced_pod.return_value = pod

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels", return_value=[pod]),
        patch.object(kubernetes_job, "terminate_job"),
    ):
        update = kubernetes_job.sync(step)

    assert update.status == HelixJobStatus.ERROR
    task_update = mock_jobs_client.update_attempt_step_task.call_args.kwargs
    assert task_update["name"] == "task-uid-1"
    assert task_update["attempt"] == step.attempt_id
    assert task_update["body"].status == HelixJobStatus.ERROR
    assert task_update["body"].error_details == {"message": "Pause deadline exceeded"}


@pytest.mark.parametrize(
    "succeeded,failed,expected",
    [(1, None, HelixJobStatus.COMPLETED), (None, 1, HelixJobStatus.ERROR), (None, None, HelixJobStatus.PAUSING)],
)
def test_sync_pausing_falls_back_to_the_job_status(kubernetes_job, test_step_pausing, succeeded, failed, expected):
    """With no readable task container, the Job's own status decides. An undecided Job keeps pausing."""
    step = _cooperative_pausing_step(test_step_pausing)
    job = _running_pause_job()
    job.status.succeeded = succeeded
    job.status.failed = failed
    kubernetes_job._batch_v1.read_namespaced_job.return_value = job

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels", return_value=[]),
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        update = kubernetes_job.sync(step)

    assert update.status == expected
    terminate.assert_not_called()


def test_sync_pausing_without_a_job_is_paused(kubernetes_job, test_step_pausing):
    """A step paused before its Job exists has nothing to wait for."""
    step = _cooperative_pausing_step(test_step_pausing)
    kubernetes_job._batch_v1.read_namespaced_job.side_effect = ApiException(status=404)

    update = kubernetes_job.sync(step)

    assert update.status == HelixJobStatus.PAUSED


def test_sync_pausing_without_a_job_is_paused_after_the_deadline(kubernetes_job, test_step_pausing):
    """A missing Job has nothing left to stop, so the deadline does not turn it into an error."""
    step = _cooperative_pausing_step(test_step_pausing, requested_ago_seconds=120, deadline_seconds=30)
    kubernetes_job._batch_v1.read_namespaced_job.side_effect = ApiException(status=404)

    assert kubernetes_job.sync(step).status == HelixJobStatus.PAUSED


@pytest.mark.parametrize("error", [ApiException(status=500), RuntimeError("connection reset")])
def test_sync_pausing_lookup_error_is_not_a_missing_job(kubernetes_job, test_step_pausing, error):
    """An unknown Job state must not mark the step paused. The reconciler retries on the next tick."""
    step = _cooperative_pausing_step(test_step_pausing)
    kubernetes_job._batch_v1.read_namespaced_job.side_effect = error

    with pytest.raises(type(error)):
        kubernetes_job.sync(step)


@pytest.mark.parametrize(
    "exited_after_request_seconds,expected",
    [(20, HelixJobStatus.PAUSED), (40, HelixJobStatus.ERROR)],
)
def test_sync_pausing_judges_an_exit_seen_late_by_its_exit_time(
    kubernetes_job, test_step_pausing, exited_after_request_seconds, expected
):
    """Exit 75 seen after the deadline still pauses when the task exited before it."""
    step = _cooperative_pausing_step(test_step_pausing, requested_ago_seconds=120, deadline_seconds=30)
    requested_at = datetime.datetime.fromisoformat(step.status_details["pause_requested_at"])
    exited_at = requested_at + datetime.timedelta(seconds=exited_after_request_seconds)
    job = _running_pause_job()
    job.status.failed = 1
    kubernetes_job._batch_v1.read_namespaced_job.return_value = job

    with (
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels",
            return_value=[_terminated_task_pod(75, finished_at=exited_at)],
        ),
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        update = kubernetes_job.sync(step)

    assert update.status == expected
    terminate.assert_called_once_with(job)


def _task_status(
    state: client.V1ContainerState | None = None,
    *,
    name: str = "nemo-job-task",
    restart_count: int = 0,
    last_state: client.V1ContainerState | None = None,
) -> client.V1ContainerStatus:
    return client.V1ContainerStatus(
        image="test-image",
        image_id="",
        name=name,
        ready=False,
        restart_count=restart_count,
        state=state,
        last_state=last_state,
    )


_WAITING = client.V1ContainerState(waiting=client.V1ContainerStateWaiting(reason="ContainerCreating"))
_RUNNING = client.V1ContainerState(running=client.V1ContainerStateRunning())
_TERMINATED = client.V1ContainerState(terminated=client.V1ContainerStateTerminated(exit_code=1))


def _pending_pod(uid: str, *statuses: client.V1ContainerStatus) -> client.V1Pod:
    """A Pending pod: unscheduled when given no container statuses, otherwise still starting."""
    return client.V1Pod(
        metadata=client.V1ObjectMeta(name=f"pod-{uid}", namespace="test-namespace", uid=uid),
        status=client.V1PodStatus(phase="Pending", container_statuses=list(statuses) or None),
    )


@pytest.mark.parametrize(
    "pods,workload_has_live_pods,expected",
    [
        pytest.param([], False, True, id="no-pods"),
        pytest.param([], True, False, id="no-pods-listed-but-the-workload-has-one"),
        pytest.param([_pending_pod("a")], True, True, id="unscheduled"),
        pytest.param([_pending_pod("a", _task_status(_WAITING))], True, True, id="creating-the-task"),
        pytest.param(
            [_pending_pod("a", _task_status(_RUNNING, name="istio-proxy"), _task_status(_WAITING))],
            True,
            True,
            id="only-a-sidecar-started",
        ),
        pytest.param([_pending_pod("a", _task_status(_RUNNING))], True, False, id="running"),
        pytest.param([_pending_pod("a", _task_status(_TERMINATED))], False, False, id="exited"),
        pytest.param(
            [_pending_pod("a", _task_status(_WAITING, restart_count=1, last_state=_TERMINATED))],
            True,
            False,
            id="restarting",
        ),
        pytest.param(
            [_pending_pod("a"), _pending_pod("b", _task_status(_RUNNING))], True, False, id="one-of-several-started"
        ),
    ],
)
def test_task_never_started(pods, workload_has_live_pods, expected):
    assert task_never_started(pods, workload_has_live_pods=workload_has_live_pods) is expected


@pytest.mark.parametrize(
    "pod",
    [
        pytest.param(_pending_pod("uid-1"), id="unscheduled"),
        pytest.param(_pending_pod("uid-1", _task_status(_WAITING)), id="creating-the-task"),
    ],
)
@pytest.mark.parametrize("requested_ago_seconds", [0, 120], ids=["before-the-deadline", "after-the-deadline"])
def test_sync_pausing_a_task_that_never_started_is_paused(
    kubernetes_job, mock_jobs_client, test_step_pausing, pod, requested_ago_seconds
):
    """A pod still waiting for GPUs has nothing to save, so the pause neither waits for an exit nor fails."""
    step = _cooperative_pausing_step(
        test_step_pausing, requested_ago_seconds=requested_ago_seconds, deadline_seconds=30
    )
    job = _running_pause_job()
    kubernetes_job._batch_v1.read_namespaced_job.return_value = job
    kubernetes_job._core_v1.read_namespaced_pod.return_value = pod

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels", return_value=[pod]),
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        update = kubernetes_job.sync(step)

    assert update.status == HelixJobStatus.PAUSED
    assert update.status_details == {"message": UNSTARTED_PAUSE_MESSAGE}
    assert not update.error_details
    terminate.assert_called_once_with(job)
    task_update = mock_jobs_client.update_attempt_step_task.call_args.kwargs
    assert task_update["name"] == "task-uid-1"
    assert task_update["body"].status == HelixJobStatus.PAUSED
    assert task_update["body"].error_details == {}


@pytest.mark.parametrize("active", [None, 0])
def test_sync_pausing_a_job_without_pods_is_paused(kubernetes_job, test_step_pausing, active):
    """A Job that has created no pod yet, for example one held by a quota, has not started its task."""
    step = _cooperative_pausing_step(test_step_pausing, requested_ago_seconds=120, deadline_seconds=30)
    job = _running_pause_job()
    job.status.active = active
    kubernetes_job._batch_v1.read_namespaced_job.return_value = job

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pods_by_labels", return_value=[]),
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        update = kubernetes_job.sync(step)

    assert update.status == HelixJobStatus.PAUSED
    terminate.assert_called_once_with(job)


def test_sync_job_cancelling_with_errored_pods(kubernetes_job, test_step_cancelling):
    """Test that a cancelling job with errored pods reports CANCELLED, not ERROR.

    Same race as suspension — K8s kills pods during cancellation.

    Regression test.
    """
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={"test-container": 137},
                completed=set(),
                active=set(),
                waiting={},
                phase="Failed",
            )
        ]
        job_update = kubernetes_job.sync(test_step_cancelling)

    assert job_update.status == HelixJobStatus.CANCELLED


def test_sync_job_cancelled_ignores_task_errors_from_termination(kubernetes_job, test_step_cancelling):
    """Task-level pod errors observed during termination must not override CANCELLED."""
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks") as mock_update_all_tasks,
    ):
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={"test-container": 137},
                completed=set(),
                active=set(),
                waiting={},
                phase="Failed",
            )
        ]
        mock_update_all_tasks.return_value = True

        job_update = kubernetes_job.sync(test_step_cancelling)

    assert job_update.status == HelixJobStatus.CANCELLED


def test_sync_job_cancelling(kubernetes_job, test_step_cancelling):
    """Test syncing a cancelling job that isn't ready to be cancelled."""
    # Mock cancelling job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = 1
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock pod status to return running pods (still terminating)
    with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.list_pod_status") as mock_list_pod_status:
        mock_list_pod_status.return_value = [
            PodStatus(
                task_id="test-task",
                name="test-pod",
                errors={},
                completed=set(),
                active={"test-container"},
                waiting={},
                phase="Running",
            )
        ]
        # Sync the job
        job_update = kubernetes_job.sync(test_step_cancelling)

    assert job_update.status == HelixJobStatus.CANCELLING


def test_sync_job_cancelling_to_cancelled(kubernetes_job, test_step_cancelling):
    """Test syncing a cancelling job."""
    # Mock cancelling job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = None
    mock_job_status.terminating = None
    mock_job_status.completion_time = None

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Sync the job
    job_update = kubernetes_job.sync(test_step_cancelling)

    assert job_update.status == HelixJobStatus.CANCELLED


def test_sync_job_failed(kubernetes_job, test_step_pending):
    """Test syncing a failed job."""
    # Mock failed job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = None
    mock_job_status.failed = 1
    mock_job_status.completion_time = None
    mock_job_status.conditions = [MagicMock(type="Failed", status="True", message="Job has failed")]

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Sync the job
    job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.ERROR


def test_sync_job_not_found(kubernetes_job, test_step_pending):
    """Test syncing a job that doesn't exist."""
    # Mock job not found
    kubernetes_job._batch_v1.read_namespaced_job.side_effect = ApiException(status=404)

    # Sync the job
    job_update = kubernetes_job.sync(test_step_pending)

    assert job_update.status == HelixJobStatus.ERROR


def test_sync_active_when_k8s_job_not_found(kubernetes_job, test_step_active):
    """Test syncing an ACTIVE step when the k8s job is already gone (e.g. deleted).

    Ensures we do not call terminate_job(None), which would raise
    'NoneType' object has no attribute 'metadata'. Instead we fall through to
    sync_active(step, None) which returns ERROR.
    """
    test_step_active.status = HelixJobStatus.ACTIVE
    kubernetes_job._batch_v1.read_namespaced_job.side_effect = ApiException(status=404)

    job_update = kubernetes_job.sync(test_step_active)

    assert job_update.status == HelixJobStatus.ERROR
    assert job_update.error_details is not None
    assert "Job not found" in job_update.error_details.get("message", "")
    # Must not attempt to delete a non-existent job (would have been terminate_job(None))
    kubernetes_job._batch_v1.delete_namespaced_job.assert_not_called()


def test_terminate_job_skips_delete_when_not_managed_by_jobs_controller(kubernetes_job):
    """terminate_job must not delete the job or configmap if the job is not managed by jobs-controller."""
    mock_job = MagicMock()
    mock_job.metadata.name = "unmanaged-job"
    mock_job.metadata.labels = {}  # No JOB_MANAGED_BY_LABEL

    kubernetes_job.terminate_job(mock_job)

    kubernetes_job._batch_v1.delete_namespaced_job.assert_not_called()
    # delete_configmap is only called after delete_namespaced_job; we never reach it
    kubernetes_job._core_v1.delete_namespaced_config_map.assert_not_called()


def test_get_kubernetes_job_list_by_labels_success(kubernetes_job):
    """get_kubernetes_job_list_by_labels calls list_namespaced_job with correct namespace and label_selector and returns items."""
    mock_job1 = MagicMock()
    mock_job1.metadata.name = "job-1"
    mock_job2 = MagicMock()
    mock_job2.metadata.name = "job-2"
    mock_list = MagicMock()
    mock_list.items = [mock_job1, mock_job2]

    kubernetes_job._batch_v1.list_namespaced_job.return_value = mock_list

    labels = KUBE_JOB_SELECTOR_LABELS
    result = kubernetes_job.get_kubernetes_job_list_by_labels(labels=labels)

    kubernetes_job._batch_v1.list_namespaced_job.assert_called_once_with(
        namespace=kubernetes_job.namespace,
        label_selector=",".join([f"{k}={v}" for k, v in labels.items()]),
    )
    assert result == [mock_job1, mock_job2]


def test_get_kubernetes_job_list_by_labels_api_error_returns_empty(kubernetes_job):
    """get_kubernetes_job_list_by_labels returns empty list on ApiException."""
    kubernetes_job._batch_v1.list_namespaced_job.side_effect = ApiException("API error")

    result = kubernetes_job.get_kubernetes_job_list_by_labels(labels=KUBE_JOB_SELECTOR_LABELS)

    assert result == []


def test_get_kubernetes_job_list_by_labels_exception_returns_empty(kubernetes_job):
    """get_kubernetes_job_list_by_labels returns empty list on any other Exception."""
    kubernetes_job._batch_v1.list_namespaced_job.side_effect = RuntimeError("unexpected error")

    result = kubernetes_job.get_kubernetes_job_list_by_labels(labels=KUBE_JOB_SELECTOR_LABELS)

    assert result == []


def test_name_for_job_truncation(kubernetes_job):
    """Test job name truncation for very long job IDs."""
    # Create a job with a very long ID
    long_job = HelixJobStepWithContext(
        id="jobstep-a" * 100 + "-",  # Very long ID with trailing dash
        job="test-job-id",
        attempt_id="test-job-attempt-id",
        fileset="test-logs-fileset",
        workspace="default",
        name="test-step-",  # Job name with trailing dash.
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu", profile="k8s_profile", container=ContainerSpec(image="test-image")
            ),
            config={"command": ["echo", "Hello"]},
            environment=[HelixJobEnvironmentVariable(name="TEST_VAR", value="test_value")],
        ),
        status_details={},
        status=HelixJobStatus.CREATED,
    )

    job_name = name_for_step(long_job)

    # Should be truncated to 63 characters and not end with dash
    assert len(job_name) <= 63
    assert not job_name.endswith("-")


def test_schedule_kubernetes_gpu(mock_nemo_client, kubernetes_execution_profile_config):
    """Test successful job scheduling."""

    gpu_executor_config = GPUExecutionProvider.model_validate(
        {
            "provider": "gpu",
            "profile": "default",
            "container": {
                "image": "hello-world:latest",
                "command": ["c1"],
            },
            "resources": {
                "num_gpus": 2,
            },
        }
    )
    step = HelixJobStepWithContext.model_validate(
        {
            "id": "test-step-id",
            "job": "test-job-id",
            "attempt_id": "test-job-attempt-id",
            "name": "test-step",
            "fileset": "test-logs-fileset",
            "workspace": "default",
            "step_spec": {
                "name": "test-step",
                "executor": gpu_executor_config.model_dump(),
                "config": {"foo": "test", "bar": 1},
                "environment": [{"name": "ENV_VAR", "value": "test_value"}],
            },
            "status": "pending",
        }
    )

    # patch the check for kubernetes
    with patch("nhx.core.jobs.controllers.backends.kubernetes.common.load_incluster_config"):
        assert step is not None
        executor = GPUKubernetesJobBackend(
            nemo_client=mock_nemo_client,
            execution_profile_config=kubernetes_execution_profile_config,
            profile_name="default",
        )

        # Mock successful job creation
        executor._batch_v1 = MagicMock()
        executor._batch_v1.create_namespaced_job.return_value = MagicMock()
        executor._core_v1 = MagicMock()
        executor._core_v1.read_namespaced_persistent_volume_claim.return_value = MagicMock()

        executor.schedule(executor_config=gpu_executor_config, step=step)

        # Verify job creation was called
        executor._batch_v1.create_namespaced_job.assert_called_once()
        call_args = executor._batch_v1.create_namespaced_job.call_args

        # Check namespace
        assert call_args.kwargs["namespace"] == "test-namespace"

        # Check job object
        job_body = call_args.kwargs["body"]
        assert job_body.api_version == "batch/v1"
        assert job_body.kind == "Job"

        # Check metadata
        assert "test-step-id" in job_body.metadata.name
        assert job_body.metadata.labels[JOB_ID_LABEL] == "test-job-id"
        assert job_body.metadata.labels[JOB_STEP_NAME_LABEL] == "test-step"
        assert job_body.metadata.labels["app"] == "nemo-job"
        assert job_body.metadata.labels[JOB_EXECUTION_BACKEND_LABEL] == "kubernetes_job"
        assert job_body.metadata.labels[JOB_EXECUTION_PROFILE_LABEL] == "default"

        # Check job spec
        assert job_body.spec.backoff_limit == 0
        assert job_body.spec.ttl_seconds_after_finished == 300

        # Check pod template
        pod_template = job_body.spec.template
        pod_spec = pod_template.spec
        pod_metadata = pod_template.metadata
        assert pod_metadata.labels[JOB_EXECUTION_BACKEND_LABEL] == "kubernetes_job"
        assert pod_metadata.labels[JOB_EXECUTION_PROFILE_LABEL] == "default"

        # Check basic pod settings
        assert pod_spec.restart_policy == "Never"
        assert pod_spec.active_deadline_seconds == 86400
        assert pod_spec.service_account_name == "default"

        # Check tolerations
        assert pod_spec.tolerations is not None
        assert len(pod_spec.tolerations) == 2
        assert pod_spec.tolerations[0].key == "nvidia.com/gpu"

        # Check node selector
        assert pod_spec.node_selector is not None
        assert pod_spec.node_selector["accelerator"] == "nvidia-tesla-v100"
        assert pod_spec.node_selector["node-type"] == "gpu"

        # Check affinity
        assert pod_spec.affinity is not None
        assert pod_spec.affinity.node_affinity is not None

        # Check containers
        assert len(pod_spec.containers) == 1
        main_container = pod_spec.containers[0]
        assert main_container.name == "nemo-job-task"
        assert main_container.image == "hello-world:latest"

        # Check resources
        num_gpus = pod_spec.containers[0].resources.limits["nvidia.com/gpu"]
        assert int(num_gpus) == 2

        # GPU steps keep whatever the image sets for device visibility
        assert "NVIDIA_VISIBLE_DEVICES" not in {env.name for env in main_container.env}

        # GPU jobs get a memory-backed /dev/shm (default 8Gi per GPU)
        dshm_vol = next((v for v in pod_spec.volumes if v.name == JOB_DSHM_VOLUME_NAME), None)
        assert dshm_vol is not None
        assert dshm_vol.empty_dir is not None
        assert dshm_vol.empty_dir.medium == "Memory"
        assert dshm_vol.empty_dir.size_limit == "16Gi"
        dshm_mount = next((vm for vm in main_container.volume_mounts if vm.name == JOB_DSHM_VOLUME_NAME), None)
        assert dshm_mount is not None
        assert dshm_mount.mount_path == "/dev/shm"

        # Check environment variables
        env_vars = {env.name: env.value for env in main_container.env}
        assert "ENV_VAR" in env_vars
        assert env_vars["ENV_VAR"] == "test_value"
        assert env_vars[NEMO_JOB_WORKSPACE_ENVVAR] == "default"
        assert env_vars[NEMO_JOB_FILESET_ENVVAR] == "test-logs-fileset"
        assert "NHX_BASE_URL" in env_vars


def test_schedule_with_storage_integration(kubernetes_job, cpu_execution_provider, test_step_pending):
    """Test that scheduling with storage integrates PVC mount correctly."""
    kubernetes_job._execution_profile_config.storage.pvc_name = "job-storage-pvc"
    mock_create_job = kubernetes_job._batch_v1.create_namespaced_job

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    # Verify job was created with storage mount
    mock_create_job.assert_called_once()
    call_args = mock_create_job.call_args
    job_body = call_args.kwargs["body"]

    # Check that the persistent storage label is set
    assert JOB_USES_PERSISTENT_STORAGE_LABEL in job_body.metadata.labels
    assert job_body.metadata.labels[JOB_USES_PERSISTENT_STORAGE_LABEL] == "true"

    # Check volumes
    volumes = job_body.spec.template.spec.volumes
    job_storage_volume = next((v for v in volumes if v.name == JOB_STORAGE_VOLUME_NAME), None)
    assert job_storage_volume is not None
    assert job_storage_volume.persistent_volume_claim.claim_name == "job-storage-pvc"

    # Check volume mounts
    main_container = job_body.spec.template.spec.containers[0]
    job_storage_mount = next((vm for vm in main_container.volume_mounts if vm.name == JOB_STORAGE_VOLUME_NAME), None)
    assert job_storage_mount is not None
    assert job_storage_mount.mount_path == "/var/test"
    assert job_storage_mount.sub_path == f"jobs/{test_step_pending.workspace}/{test_step_pending.job}"

    # Check permissions init container (mounts full volume, creates subpath and chmods in one shot)
    init_containers = job_body.spec.template.spec.init_containers
    fix_permissions_container = next((c for c in init_containers if c.name == "fix-permissions"), None)
    assert fix_permissions_container is not None
    fix_permissions_mount = fix_permissions_container.volume_mounts[0]
    assert fix_permissions_mount.name == JOB_STORAGE_VOLUME_NAME
    assert fix_permissions_mount.mount_path == "/vol"
    assert fix_permissions_mount.sub_path is None  # full volume mount; container creates subpath via mkdir
    expected_subpath = f"jobs/{test_step_pending.workspace}/{test_step_pending.job}"
    assert f"/vol/{expected_subpath}" in " ".join(fix_permissions_container.command or [])
    assert "mkdir -p" in " ".join(fix_permissions_container.command or [])
    assert "chmod -R 777" in " ".join(fix_permissions_container.command or [])

    # No launcher_image is configured, so the launcher comes from the platform API image, as the chart sets it.
    from nemo_helix_plugin.jobs.image import get_qualified_image

    launcher_injector = next(c for c in init_containers if c.name == "launcher-injector")
    assert launcher_injector.image == get_qualified_image("nhx-api")

    # Check the job container has a termination message policy set
    assert main_container.termination_message_policy == "FallbackToLogsOnError"


def test_schedule_nemo_job_secrets_format_same_and_cross_workspace(kubernetes_job, cpu_execution_provider):
    """NEMO_JOB_SECRETS env var is correctly formatted for same-workspace and cross-workspace secret refs.

    Jobs can reference secrets from other workspaces when the user has permissions.
    Format must be ENV_VAR=workspace/secret_name; cross-workspace refs use explicit workspace/secret_name.
    """
    test_step = HelixJobStepWithContext(
        id="test-step-id",
        job="test-job-id",
        workspace="default",
        attempt_id="test-job-attempt-id",
        name="test-step",
        fileset="test-logs-fileset",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu", profile="default", container=ContainerSpec(image="test-image")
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

    kubernetes_job.schedule(cpu_execution_provider, test_step)
    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args
    job_body = call_args.kwargs["body"]
    main_container = job_body.spec.template.spec.containers[0]
    env_vars = {env.name: env.value for env in main_container.env}

    nemo_secrets = env_vars.get("NEMO_JOB_SECRETS", "")
    assert "LOCAL_SECRET=default/local-secret#secret-local" in nemo_secrets
    assert "CROSS_WORKSPACE_SECRET=other-ws/shared-secret#secret-shared" in nemo_secrets
    parts = [p.strip() for p in nemo_secrets.split(",")]
    assert len(parts) == 2
    assert set(parts) == {
        "LOCAL_SECRET=default/local-secret#secret-local",
        "CROSS_WORKSPACE_SECRET=other-ws/shared-secret#secret-shared",
    }


def test_schedule_injects_opensandbox_secret_env_when_cluster_capable(
    kubernetes_job, cpu_execution_provider, test_step_pending, mock_platform_config
):
    mock_platform_config.sandbox_cluster_capable = True
    mock_platform_config.sandbox_server_domain = "opensandbox-server.opensandbox-system.svc.cluster.local"
    mock_platform_config.sandbox_api_key_secret = "opensandbox-server-api-key"
    mock_platform_config.sandbox_api_key_secret_key = "api-key"

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)
    job_body = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    env_by_name = {env.name: env for env in job_body.spec.template.spec.containers[0].env}

    assert env_by_name["OPEN_SANDBOX_DOMAIN"].value == ("opensandbox-server.opensandbox-system.svc.cluster.local")
    secret_ref = env_by_name["OPEN_SANDBOX_API_KEY"].value_from.secret_key_ref
    assert secret_ref.name == "opensandbox-server-api-key"
    assert secret_ref.key == "api-key"
    assert env_by_name["OPEN_SANDBOX_API_KEY"].value is None


def test_schedule_hides_gpus_from_cpu_steps(kubernetes_job, cpu_execution_provider, test_step_pending):
    """CPU steps run NGC-derived images that bake in NVIDIA_VISIBLE_DEVICES=all."""
    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    job_body = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    env_vars = {env.name: env.value for env in job_body.spec.template.spec.containers[0].env}
    assert env_vars["NVIDIA_VISIBLE_DEVICES"] == "void"


def test_schedule_lets_profile_override_gpu_visibility_for_cpu_steps(
    kubernetes_job, cpu_execution_provider, test_step_pending
):
    kubernetes_job._execution_profile_config.env = {"NVIDIA_VISIBLE_DEVICES": "all"}

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    job_body = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    visibility = [
        env.value for env in job_body.spec.template.spec.containers[0].env if env.name == "NVIDIA_VISIBLE_DEVICES"
    ]
    assert visibility == ["all"]


def test_schedule_omits_opensandbox_env_when_cluster_not_capable(
    kubernetes_job, cpu_execution_provider, test_step_pending, mock_platform_config
):
    mock_platform_config.sandbox_cluster_capable = False
    mock_platform_config.sandbox_server_domain = "opensandbox-server.opensandbox-system.svc.cluster.local"
    mock_platform_config.sandbox_api_key_secret = "opensandbox-server-api-key"

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)
    job_body = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    env_names = {env.name for env in job_body.spec.template.spec.containers[0].env}
    assert "OPEN_SANDBOX_DOMAIN" not in env_names
    assert "OPEN_SANDBOX_API_KEY" not in env_names


def test_schedule_without_storage_no_label(kubernetes_job, cpu_execution_provider):
    """Test that scheduling without persistent storage sets the persistent storage label to 'false'."""
    # Create a step without PERSISTENT_JOB_STORAGE_PATH_ENVVAR
    test_step_no_storage = HelixJobStepWithContext(
        id="test-step-id",
        job="test-job-id",
        workspace="default",
        attempt_id="test-job-attempt-id",
        name="test-step",
        fileset="test-logs-fileset",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu", profile="default", container=ContainerSpec(image="test-image")
            ),
            config={},
            environment=[
                HelixJobEnvironmentVariable(name="ENV_VAR", value="test_value"),
                # Note: NO PERSISTENT_JOB_STORAGE_PATH_ENVVAR here
                HelixJobEnvironmentVariable(name=EPHEMERAL_TASK_STORAGE_PATH_ENVVAR, value="/var/tmp"),
            ],
        ),
        status=HelixJobStatus.PENDING,
    )

    mock_create_job = kubernetes_job._batch_v1.create_namespaced_job

    kubernetes_job.schedule(cpu_execution_provider, test_step_no_storage)

    # Verify job was created
    mock_create_job.assert_called_once()
    call_args = mock_create_job.call_args
    job_body = call_args.kwargs["body"]

    # Check that the persistent storage label is always set; "false" when not using persistent storage
    assert JOB_USES_PERSISTENT_STORAGE_LABEL in job_body.metadata.labels
    assert job_body.metadata.labels[JOB_USES_PERSISTENT_STORAGE_LABEL] == "false"


def test_schedule_with_additional_volumes(kubernetes_job, cpu_execution_provider, test_step_pending):
    """Test that scheduling with additional volumes integrates correctly."""
    kubernetes_job._execution_profile_config.storage.pvc_name = "job-storage-pvc"
    kubernetes_job._execution_profile_config.storage.additional_volumes = [
        KubernetesVolume(
            name="extra-volume-1",
            persistent_volume_claim=KubernetesPersistentVolumeClaim(claim_name="extra-pvc-1"),
        ),
        KubernetesVolume(
            name="extra-volume-2",
            empty_dir=KubernetesEmptyDirVolume(medium="Memory"),
        ),
        KubernetesVolume(
            name="extra-volume-3",
            secret=KubernetesSecretVolume(
                secret_name="extra-secret",
                items=[KubernetesKeyToPath(key="ca.crt", path="ca.crt")],
            ),
        ),
    ]
    kubernetes_job._execution_profile_config.storage.additional_volume_mounts = [
        KubernetesVolumeMount(name="extra-volume-1", mount_path="/mnt/extra-1"),
        KubernetesVolumeMount(name="extra-volume-2", mount_path="/mnt/extra-2"),
        KubernetesVolumeMount(name="extra-volume-3", mount_path="/mnt/extra-3", read_only=True),
    ]
    mock_create_job = kubernetes_job._batch_v1.create_namespaced_job

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    # Verify job was created with storage mount
    mock_create_job.assert_called_once()
    call_args = mock_create_job.call_args
    job_body = call_args.kwargs["body"]

    # Check that the extra volumes are mounted
    volumes = job_body.spec.template.spec.volumes
    extra_volume_1 = next((v for v in volumes if v.name == "extra-volume-1"), None)
    assert extra_volume_1 is not None
    assert extra_volume_1.persistent_volume_claim.claim_name == "extra-pvc-1"
    extra_volume_2 = next((v for v in volumes if v.name == "extra-volume-2"), None)
    assert extra_volume_2 is not None
    assert extra_volume_2.empty_dir.medium == "Memory"
    extra_volume_3 = next((v for v in volumes if v.name == "extra-volume-3"), None)
    assert extra_volume_3 is not None
    assert extra_volume_3.secret.secret_name == "extra-secret"
    assert extra_volume_3.secret.items[0].key == "ca.crt"

    # Check volume mounts
    main_container = job_body.spec.template.spec.containers[0]
    volume_mounts = {mount.name: mount for mount in main_container.volume_mounts}
    assert volume_mounts["extra-volume-3"].mount_path == "/mnt/extra-3"
    assert volume_mounts["extra-volume-3"].read_only is True
    job_storage_mount = next((vm for vm in main_container.volume_mounts if vm.name == "extra-volume-1"), None)
    assert job_storage_mount is not None
    assert job_storage_mount.mount_path == "/mnt/extra-1"
    job_storage_mount = next((vm for vm in main_container.volume_mounts if vm.name == "extra-volume-2"), None)
    assert job_storage_mount is not None
    assert job_storage_mount.mount_path == "/mnt/extra-2"


@pytest.mark.parametrize("cleanup_completed_jobs_immediately", [True, False])
def test_cleanup_steps_by_ttl(kubernetes_job, cleanup_completed_jobs_immediately):
    kubernetes_job._execution_profile_config.cleanup_completed_jobs_immediately = cleanup_completed_jobs_immediately

    # Step cleanup proceeds for terminal steps or when the step entity is gone.
    kubernetes_job.check_step_is_terminal = MagicMock(return_value=True)

    # Mock active job status
    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False

    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = 1
    mock_job_status.failed = None
    mock_job_status.completion_time = datetime.datetime.now(datetime.UTC)

    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    mock_job.metadata.name = "test-job-completed"
    mock_job.metadata.labels = {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
    }

    mock_failed_job_spec = MagicMock()
    mock_failed_job_spec.suspend = False

    mock_failed_job_status = MagicMock()
    mock_failed_job_status.active = None
    mock_failed_job_status.succeeded = None
    mock_failed_job_status.failed = 1
    mock_failed_job_status.completion_time = None
    mock_failed_job_status.conditions = [MagicMock(type="Failed", status="True", message="Job has failed")]

    mock_failed_job = MagicMock()
    mock_failed_job.status = mock_failed_job_status
    mock_failed_job.spec = mock_failed_job_spec
    mock_failed_job.metadata.name = "test-job-failed"
    mock_failed_job.metadata.labels = {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
    }

    mock_active_job_spec = MagicMock()
    mock_active_job_spec.suspend = False

    mock_active_job_status = MagicMock()
    mock_active_job_status.active = 1
    mock_active_job_status.succeeded = None
    mock_active_job_status.failed = None
    mock_active_job_status.completion_time = None
    mock_active_job_status.conditions = None

    mock_active_job = MagicMock()
    mock_active_job.status = mock_active_job_status
    mock_active_job.spec = mock_active_job_spec
    mock_active_job.metadata.name = "test-job-active"
    mock_active_job.metadata.labels = {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "test-job-id",
        JOB_STEP_NAME_LABEL: "test-step",
    }

    mock_job_list = [mock_job, mock_failed_job, mock_active_job]
    mock_jobv1list = MagicMock()
    mock_jobv1list.items = mock_job_list
    kubernetes_job._batch_v1.list_namespaced_job.return_value = mock_jobv1list

    kubernetes_job.cleanup_steps()

    # Cleanup must list jobs using the selector that includes JOB_MANAGED_BY so only jobs-controller jobs are cleaned
    list_call = kubernetes_job._batch_v1.list_namespaced_job.call_args
    label_selector = list_call.kwargs["label_selector"]
    expected_selector = ",".join([f"{k}={v}" for k, v in KUBE_JOB_SELECTOR_LABELS.items()])
    assert label_selector == expected_selector
    assert f"{JOB_MANAGED_BY_LABEL}={JOB_MANAGED_BY_JOBS_CONTROLLER}" in label_selector

    if cleanup_completed_jobs_immediately:
        kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()
        assert kubernetes_job._batch_v1.delete_namespaced_job.call_args.kwargs["name"] == "test-job-completed"
    else:
        assert kubernetes_job._batch_v1.delete_namespaced_job.call_count == 0


def test_cleanup_pending_by_ttl(kubernetes_job, test_step_pending):
    """Test that sync of a PENDING step transitions to an ERROR state when step's created_at exceeds TTL."""
    # Get the TTL configuration (default is 30 minutes)
    ttl_seconds = kubernetes_job._execution_profile_config.ttl_seconds_before_active

    # Set the step to PENDING status
    test_step_pending.status = HelixJobStatus.PENDING

    # Create a step with an created_at timestamp that exceeds the TTL (35 minutes ago)
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_step_pending.created_at = old_timestamp
    test_step_pending.updated_at = old_timestamp

    # Create a mock Kubernetes Job that the sync method will find (with managed-by label so terminate_job deletes it)
    mock_job = MagicMock()
    mock_job.metadata.name = "test-job-pending"
    mock_job.metadata.labels = {JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER}
    mock_job.status.active = None
    mock_job.status.completion_time = None
    mock_job.status.failed = None

    # Mock get_job_by_name to return our job
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock get_kube_job_events to return some events
    with patch.object(kubernetes_job, "get_kube_job_events", return_value=[]):
        # Mock update_all_tasks
        with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks"):
            # Call sync which should detect the TTL timeout
            result = kubernetes_job.sync(test_step_pending)

    # Verify that it returns an ERROR status with timeout message
    assert result.status == HelixJobStatus.ERROR.value
    assert result.status_details["message"] == "Job timed out after reaching max TTL of 1800 seconds"
    assert result.error_details == {"message": "Job timed out after reaching max TTL of 1800 seconds"}

    # Verify that the job was terminated (delete_namespaced_job was called)
    kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()
    call_args = kubernetes_job._batch_v1.delete_namespaced_job.call_args
    assert call_args.kwargs["name"] == "test-job-pending"
    assert call_args.kwargs["namespace"] == "test-namespace"


def test_cleanup_active_by_ttl(kubernetes_job, test_step_active):
    """Test that sync of an ACTIVE step transitions to an ERROR state when step's created_at exceeds TTL."""
    # Get the TTL configuration for active jobs (default is 24 hours)
    ttl_seconds = kubernetes_job._execution_profile_config.ttl_seconds_active

    # Set the step to ACTIVE status
    test_step_active.status = HelixJobStatus.ACTIVE

    # Create a step with an created_at timestamp that exceeds the TTL (25 hours ago)
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 3600)
    test_step_active.created_at = old_timestamp

    # Create a mock Kubernetes Job that the sync method will find (with managed-by label so terminate_job deletes it)
    mock_job = MagicMock()
    mock_job.metadata.name = "test-job-active"
    mock_job.metadata.labels = {JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER}
    mock_job.status.active = 1
    mock_job.status.completion_time = None
    mock_job.status.failed = None

    # Mock get_job_by_name to return our job
    kubernetes_job._batch_v1.read_namespaced_job.return_value = mock_job

    # Mock get_kube_job_events to return some events
    with patch.object(kubernetes_job, "get_kube_job_events", return_value=[]):
        # Mock update_all_tasks
        with patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks"):
            # Call sync which should detect the TTL timeout
            result = kubernetes_job.sync(test_step_active)

    # Verify that it returns an ERROR status with timeout message
    assert result.status == HelixJobStatus.ERROR.value
    assert result.status_details["message"] == "Job timed out after reaching max TTL of 86400 seconds"
    assert result.error_details == {"message": "Job timed out after reaching max TTL of 86400 seconds"}

    # Verify that the job was terminated (delete_namespaced_job was called)
    kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()
    call_args = kubernetes_job._batch_v1.delete_namespaced_job.call_args
    assert call_args.kwargs["name"] == "test-job-active"
    assert call_args.kwargs["namespace"] == "test-namespace"


@pytest.mark.parametrize(
    ("job_status", "expected_status", "expected_message"),
    [
        pytest.param(
            client.V1JobStatus(
                active=None,
                completion_time=datetime.datetime.now(datetime.timezone.utc),
                failed=None,
                succeeded=1,
            ),
            HelixJobStatus.COMPLETED,
            "Job has completed successfully at",
            id="complete",
        ),
        pytest.param(
            client.V1JobStatus(
                active=None,
                completion_time=None,
                failed=1,
                succeeded=None,
                conditions=[client.V1JobCondition(type="Failed", status="True", message="BackoffLimitExceeded")],
            ),
            HelixJobStatus.ERROR,
            "Job failed: BackoffLimitExceeded",
            id="failed",
        ),
        pytest.param(
            client.V1JobStatus(
                active=None,
                completion_time=None,
                failed=None,
                succeeded=None,
                conditions=[client.V1JobCondition(type="Failed", status="True", message="DeadlineExceeded")],
            ),
            HelixJobStatus.ERROR,
            "Job failed: DeadlineExceeded",
            id="failed-condition-without-failed-count",
        ),
        pytest.param(
            client.V1JobStatus(
                active=None,
                completion_time=None,
                failed=0,
                succeeded=None,
                conditions=[client.V1JobCondition(type="Failed", status="True", message="DeadlineExceeded")],
            ),
            HelixJobStatus.ERROR,
            "Job failed: DeadlineExceeded",
            id="failed-condition-with-zero-failed-count",
        ),
        pytest.param(
            client.V1JobStatus(
                active=None,
                completion_time=None,
                failed=1,
                succeeded=None,
                conditions=[],
            ),
            HelixJobStatus.ERROR,
            "Job reports 1 failure(s) but no Failed condition is True yet",
            id="failed-count-before-failed-condition",
        ),
    ],
)
@pytest.mark.parametrize("step_name", ["test_step_pending", "test_step_active"])
def test_sync_past_ttl_keeps_the_outcome_of_a_job_kubernetes_already_finished(
    kubernetes_job, request, step_name, job_status, expected_status, expected_message
):
    """The reconciler can reach a step after its TTL even though Kubernetes finished the Job long ago.

    Neither the TTL timeout nor the staleness timeout, which sees the tasks' old timestamps, may delete
    that Job or replace its real outcome.
    """
    step = request.getfixturevalue(step_name)
    config = kubernetes_job._execution_profile_config
    ttl_seconds = (
        config.ttl_seconds_before_active if step.status == HelixJobStatus.PENDING else config.ttl_seconds_active
    )
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    step.created_at = old_timestamp
    step.updated_at = old_timestamp
    kubernetes_job._batch_v1.read_namespaced_job.return_value = _kubernetes_job_for_step(step, status=job_status)
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[])

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
        patch.object(kubernetes_job, "check_step_is_stale", return_value=True),
    ):
        result = kubernetes_job.sync(step)

    assert result.status == expected_status.value
    assert result.status_details["message"].startswith(expected_message)
    kubernetes_job._batch_v1.delete_namespaced_job.assert_not_called()


def test_sync_past_ttl_times_out_a_failed_job_without_conditions(kubernetes_job, test_step_pending):
    """A counted failure with no conditions is not finished, because the mapper cannot report an outcome for it.

    Sparing it would leave the step pending with no TTL to end it.
    """
    ttl_seconds = kubernetes_job._execution_profile_config.ttl_seconds_before_active
    old_timestamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ttl_seconds + 300)
    test_step_pending.created_at = old_timestamp
    test_step_pending.updated_at = old_timestamp
    kubernetes_job._batch_v1.read_namespaced_job.return_value = _kubernetes_job_for_step(
        test_step_pending,
        status=client.V1JobStatus(
            active=None,
            completion_time=None,
            failed=1,
            succeeded=None,
            conditions=None,
        ),
    )

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        result = kubernetes_job.sync(test_step_pending)

    assert result.status == HelixJobStatus.ERROR.value
    assert result.error_details == {"message": f"Job timed out after reaching max TTL of {ttl_seconds} seconds"}
    kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()


def test_cleanup_active_by_the_step_ttl(kubernetes_job, test_step_active):
    """A TTL in the step's lifecycle replaces the execution profile's."""
    assert test_step_active.step_spec is not None
    test_step_active.step_spec.lifecycle = StepLifecycle(ttl_seconds_active=3600)
    test_step_active.status = HelixJobStatus.ACTIVE
    test_step_active.created_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = _kubernetes_job_for_step(test_step_active)

    with (
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks"),
    ):
        result = kubernetes_job.sync(test_step_active)

    assert result.status == HelixJobStatus.ERROR.value
    assert result.error_details == {"message": "Job timed out after reaching max TTL of 3600 seconds"}
    kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()


def test_schedule_sets_the_pod_deadline_from_the_step_ttl(kubernetes_job, cpu_execution_provider, test_step_pending):
    assert test_step_pending.step_spec is not None
    test_step_pending.step_spec.lifecycle = StepLifecycle(ttl_seconds_active=259200)

    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    job_body = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert job_body.spec.template.spec.active_deadline_seconds == 259200


# =============================================================================
# Auth Context Tests
# =============================================================================


@pytest.fixture
def test_step_pending_with_auth_context() -> HelixJobStepWithContext:
    """Create a test job step with auth context for testing."""
    from nhx.common.auth import AuthContext

    return HelixJobStepWithContext(
        id="test-step-id",
        job="test-job-id",
        attempt_id="test-job-attempt-id",
        fileset="test-logs-fileset",
        workspace="default",
        name="test-step",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu",
                profile="default",
                container=ContainerSpec(image="nvidia/cuda:11.8-runtime-ubuntu20.04"),
            ),
            config={},
            environment=[
                HelixJobEnvironmentVariable(name="ENV_VAR", value="test_value"),
                HelixJobEnvironmentVariable(name=PERSISTENT_JOB_STORAGE_PATH_ENVVAR, value="/var/test"),
                HelixJobEnvironmentVariable(name=EPHEMERAL_TASK_STORAGE_PATH_ENVVAR, value="/var/tmp"),
            ],
        ),
        status=HelixJobStatus.PENDING,
        auth_context=AuthContext(
            principal_id="creator@example.com",
            principal_email="creator@example.com",
            principal_groups=["engineering", "ml-team"],
        ),
    )


def test_kubernetes_job_schedule_with_auth_context(
    kubernetes_job, cpu_execution_provider, test_step_pending_with_auth_context, deployment_otel_settings
):
    """Test that scheduling sets NHX_PRINCIPAL and launcher OTLP headers when auth_context is present.

    Verifies GitLab issue #3390 Gap 2: job tasks should run with the creating
    user's auth context, propagated via the NHX_PRINCIPAL environment variable
    and private launcher OTLP headers for authenticated telemetry export.
    """
    import json

    from nhx.common.auth.models import NHX_PRINCIPAL_ENVVAR

    # Mock successful job creation
    kubernetes_job._batch_v1.create_namespaced_job.return_value = MagicMock()

    # Schedule the job
    kubernetes_job.schedule(cpu_execution_provider, test_step_pending_with_auth_context)

    # Verify job creation was called
    kubernetes_job._batch_v1.create_namespaced_job.assert_called_once()
    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args

    # Get container env vars
    job_body = call_args.kwargs["body"]
    pod_spec = job_body.spec.template.spec
    main_container = pod_spec.containers[0]
    env_vars = {env.name: env.value for env in main_container.env if env.value is not None}
    env_var_names = {env.name for env in main_container.env}

    # Verify NHX_PRINCIPAL env var is set
    assert NHX_PRINCIPAL_ENVVAR in env_vars
    principal_json = env_vars[NHX_PRINCIPAL_ENVVAR]
    principal_data = json.loads(principal_json)

    assert principal_data == {
        "id": "creator@example.com",
        "email": "creator@example.com",
        "groups": ["engineering", "ml-team"],
        "authz_aliases": [],
        "on_behalf_of_authz_aliases": [],
    }

    # Verify launcher application log auth is not configured through env headers.
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_HEADERS" not in env_var_names
    assert "NHX_JOB_LAUNCHER_LOGS_EXPORTER" not in env_var_names
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_PROTOCOL" not in env_var_names

    # Verify no globally scoped OTEL header environment variables are set
    assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in env_var_names
    assert env_vars["OTEL_LOGS_EXPORTER"] == "none"
    assert "OTEL_SERVICE_NAME" not in env_var_names
    assert "OTEL_EXPORTER_OTLP_LOGS_HEADERS" not in env_var_names


def test_kubernetes_job_schedule_without_auth_context(kubernetes_job, cpu_execution_provider, test_step_pending):
    """Test that auth env vars are NOT set when auth_context is absent."""
    # Mock successful job creation
    kubernetes_job._batch_v1.create_namespaced_job.return_value = MagicMock()

    # Schedule the job (test_step_pending has no auth_context)
    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    # Verify job creation was called
    kubernetes_job._batch_v1.create_namespaced_job.assert_called_once()
    call_args = kubernetes_job._batch_v1.create_namespaced_job.call_args

    # Get container env vars
    job_body = call_args.kwargs["body"]
    pod_spec = job_body.spec.template.spec
    main_container = pod_spec.containers[0]
    env_vars = {env.name: env.value for env in main_container.env if env.value is not None}

    env_var_names = {env.name for env in main_container.env}

    # Verify auth env vars are NOT set
    assert NHX_PRINCIPAL_ENVVAR not in env_vars
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_HEADERS" not in env_var_names
    assert "NHX_JOB_LAUNCHER_LOGS_EXPORTER" not in env_var_names
    assert "NHX_JOB_LAUNCHER_OTLP_LOGS_PROTOCOL" not in env_var_names


def test_kubernetes_job_registers_pod_uid_workload_delegation(
    kubernetes_job, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    test_step_pending_with_auth_context.status = HelixJobStatus.PENDING
    ttl_seconds_active = 900
    kubernetes_job._execution_profile_config.ttl_seconds_active = ttl_seconds_active
    pod = _kubernetes_pod("pod-uid-123")
    k8s_job = _kubernetes_job_for_step(test_step_pending_with_auth_context)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = k8s_job
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[pod])
    before_sync = datetime.datetime.now(datetime.timezone.utc)

    expected_name = reference_delegation_name(
        workload_audience="nemo-helix",
        workload_subject="system:serviceaccount:test-namespace:default",
        bound_reference_name=KUBERNETES_POD_UID_REFERENCE_NAME,
        bound_reference_value="pod-uid-123",
    )

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(kubernetes_job._workload_delegations, "_register_workload_delegation") as register_delegation,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.sync(test_step_pending_with_auth_context)

    assert update.status == HelixJobStatus.ACTIVE
    register_delegation.assert_called_once()
    delegation = register_delegation.call_args.args[0]
    assert delegation.name == expected_name
    assert delegation.workload_subject == "system:serviceaccount:test-namespace:default"
    assert delegation.workload_audience == "nemo-helix"
    assert delegation.workload_workspace == test_step_pending_with_auth_context.workspace
    assert delegation.workload_kind == "job"
    assert delegation.workload_id == test_step_pending_with_auth_context.job
    assert delegation.workload_generation == (
        f"{test_step_pending_with_auth_context.attempt_id}/{test_step_pending_with_auth_context.id}/pod-uid-123"
    )
    assert delegation.job_id == test_step_pending_with_auth_context.job
    assert delegation.attempt_id == test_step_pending_with_auth_context.attempt_id
    assert delegation.step_id == test_step_pending_with_auth_context.id
    assert delegation.auth_context.principal_id == "creator@example.com"
    assert delegation.bound_reference_name == KUBERNETES_POD_UID_REFERENCE_NAME
    assert delegation.bound_reference_value == "pod-uid-123"
    assert delegation.opaque_subject_token_hash is None
    expected_ttl_seconds = ttl_seconds_active + WORKLOAD_DELEGATION_TTL_BUFFER_SECONDS
    assert (
        before_sync + datetime.timedelta(seconds=expected_ttl_seconds)
        <= delegation.expires_at
        <= datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=expected_ttl_seconds)
    )


def test_kubernetes_job_skips_workload_delegation_when_pod_uid_is_missing(
    kubernetes_job, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    test_step_pending_with_auth_context.status = HelixJobStatus.PENDING
    pod = _kubernetes_pod("pod-uid-123")
    pod.metadata.uid = None
    k8s_job = _kubernetes_job_for_step(test_step_pending_with_auth_context)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = k8s_job
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[pod])

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(kubernetes_job._workload_delegations, "_register_workload_delegation") as register_delegation,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.sync(test_step_pending_with_auth_context)

    assert update.status == HelixJobStatus.ACTIVE
    register_delegation.assert_not_called()


def test_kubernetes_job_skips_workload_delegation_when_job_labels_are_missing(
    kubernetes_job, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    test_step_pending_with_auth_context.status = HelixJobStatus.PENDING
    k8s_job = _kubernetes_job_for_step(test_step_pending_with_auth_context)
    del k8s_job.metadata.labels[JOB_STEP_ID_LABEL]
    kubernetes_job._batch_v1.read_namespaced_job.return_value = k8s_job

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(kubernetes_job._workload_delegations, "_register_workload_delegation") as register_delegation,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.sync(test_step_pending_with_auth_context)

    assert update.status == HelixJobStatus.PENDING
    register_delegation.assert_not_called()


@pytest.mark.parametrize(
    "conflict,expected_calls",
    [
        (WorkloadDelegationAlreadyActiveError("exists"), 1),
        (WorkloadDelegationConflictError("registration raced"), 2),
    ],
)
def test_kubernetes_job_workload_delegation_conflict_handling(
    kubernetes_job,
    test_step_pending_with_auth_context,
    workload_exchange_auth_config,
    conflict: WorkloadDelegationConflictError,
    expected_calls: int,
):
    test_step_pending_with_auth_context.status = HelixJobStatus.PENDING
    pod = _kubernetes_pod("pod-uid-123")
    k8s_job = _kubernetes_job_for_step(test_step_pending_with_auth_context)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = k8s_job
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[pod])

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(
            kubernetes_job._workload_delegations,
            "_register_workload_delegation",
            side_effect=conflict,
        ) as register_delegation,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        first_update = kubernetes_job.sync(test_step_pending_with_auth_context)
        second_update = kubernetes_job.sync(test_step_pending_with_auth_context)

    assert first_update.status == HelixJobStatus.ACTIVE
    assert second_update.status == HelixJobStatus.ACTIVE
    assert register_delegation.call_count == expected_calls


def test_kubernetes_job_registration_failure_does_not_block_status_and_retries(
    kubernetes_job, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    test_step_pending_with_auth_context.status = HelixJobStatus.PENDING
    pod = _kubernetes_pod("pod-uid-123")
    k8s_job = _kubernetes_job_for_step(test_step_pending_with_auth_context)
    kubernetes_job._batch_v1.read_namespaced_job.return_value = k8s_job
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[pod])

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(
            kubernetes_job._workload_delegations,
            "_register_workload_delegation",
            side_effect=RuntimeError("store offline"),
        ) as register_delegation,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        first_update = kubernetes_job.sync(test_step_pending_with_auth_context)
        second_update = kubernetes_job.sync(test_step_pending_with_auth_context)

    assert first_update.status == HelixJobStatus.ACTIVE
    assert second_update.status == HelixJobStatus.ACTIVE
    assert register_delegation.call_count == 2
    job_key = f"test-namespace/{name_for_step(test_step_pending_with_auth_context)}"
    assert kubernetes_job._workload_delegations._delegations_by_target_key.get(job_key, set()) == set()


def test_kubernetes_job_revokes_pod_uid_workload_delegation_when_job_finishes(
    kubernetes_job, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    test_step_pending_with_auth_context.status = HelixJobStatus.ACTIVE
    pod = _kubernetes_pod("pod-uid-123", phase="Succeeded")
    k8s_job = _kubernetes_job_for_step(
        test_step_pending_with_auth_context,
        status=client.V1JobStatus(
            active=None,
            completion_time=datetime.datetime.now(datetime.timezone.utc),
            failed=None,
            succeeded=1,
        ),
    )
    kubernetes_job._batch_v1.read_namespaced_job.return_value = k8s_job
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[pod])

    expected_name = reference_delegation_name(
        workload_audience="nemo-helix",
        workload_subject="system:serviceaccount:test-namespace:default",
        bound_reference_name=KUBERNETES_POD_UID_REFERENCE_NAME,
        bound_reference_value="pod-uid-123",
    )

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(kubernetes_job._workload_delegations, "_revoke_workload_delegation") as revoke_delegation,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.sync(test_step_pending_with_auth_context)

    assert update.status == HelixJobStatus.COMPLETED
    revoke_delegation.assert_called_once_with(expected_name)


def test_kubernetes_job_revokes_recorded_workload_delegation_when_pods_are_gone(
    kubernetes_job, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    test_step_pending_with_auth_context.status = HelixJobStatus.ACTIVE
    k8s_job = _kubernetes_job_for_step(
        test_step_pending_with_auth_context,
        status=client.V1JobStatus(
            active=None,
            completion_time=datetime.datetime.now(datetime.timezone.utc),
            failed=None,
            succeeded=1,
        ),
    )
    job_key = f"test-namespace/{name_for_step(test_step_pending_with_auth_context)}"
    kubernetes_job._workload_delegations._delegations_by_target_key[job_key] = {"ref:recorded-delegation"}
    kubernetes_job._batch_v1.read_namespaced_job.return_value = k8s_job
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[])

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(kubernetes_job._workload_delegations, "_revoke_workload_delegation") as revoke_delegation,
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.sync(test_step_pending_with_auth_context)

    assert update.status == HelixJobStatus.COMPLETED
    revoke_delegation.assert_called_once_with("ref:recorded-delegation")
    assert job_key not in kubernetes_job._workload_delegations._delegations_by_target_key


def test_kubernetes_job_revokes_pod_uid_workload_delegation_when_job_deleted(
    kubernetes_job, test_step_pending_with_auth_context, workload_exchange_auth_config
):
    pod = _kubernetes_pod("pod-uid-123", phase="Succeeded")
    k8s_job = _kubernetes_job_for_step(test_step_pending_with_auth_context)
    kubernetes_job._core_v1.list_namespaced_pod.return_value = client.V1PodList(items=[pod])

    expected_name = reference_delegation_name(
        workload_audience="nemo-helix",
        workload_subject="system:serviceaccount:test-namespace:default",
        bound_reference_name=KUBERNETES_POD_UID_REFERENCE_NAME,
        bound_reference_value="pod-uid-123",
    )

    with (
        patch("nhx.common.config.get_auth_config", return_value=workload_exchange_auth_config),
        patch.object(kubernetes_job._workload_delegations, "_revoke_workload_delegation") as revoke_delegation,
    ):
        kubernetes_job.terminate_job(k8s_job)

    revoke_delegation.assert_called_once_with(expected_name)
    kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()


def test_cleanup_steps_with_multi_step_job_only_first_step_complete(kubernetes_job):
    """Test cleanup_steps with a multi-step job where only the first step is complete.

    Simulates a job with 2 steps where:
    - Step 1 job has completed successfully (terminal)
    - Step 2 job is still active (non-terminal)
    - The overall job itself is not terminal (active)

    Persistent storage should NOT be cleaned up.
    """
    kubernetes_job._execution_profile_config.cleanup_completed_jobs_immediately = True
    kubernetes_job._execution_profile_config.storage = MagicMock()
    kubernetes_job._execution_profile_config.storage.pvc_name = "job-storage-pvc"
    kubernetes_job._execution_profile_config.storage.volume_permissions_image = "busybox"

    # Mock check_step_is_terminal: step1 terminal (True), step2 not terminal (False)
    def check_step_side_effect(job, step_name, workspace, attempt_id=None):
        return step_name == "step1"

    kubernetes_job.check_step_is_terminal = MagicMock(side_effect=check_step_side_effect)

    # Mock persistent storage cleanup eligibility to return False (job has more steps)
    kubernetes_job.check_job_persistent_storage_cleanup_allowed = MagicMock(return_value=False)

    # Create mock Kubernetes job for step 1 that completed successfully
    mock_job_step1_spec = MagicMock()
    mock_job_step1_spec.suspend = False

    mock_job_step1_status = MagicMock()
    mock_job_step1_status.active = None
    mock_job_step1_status.succeeded = 1
    mock_job_step1_status.failed = None
    mock_job_step1_status.completion_time = datetime.datetime.now(datetime.UTC)

    mock_job_step1 = MagicMock()
    mock_job_step1.status = mock_job_step1_status
    mock_job_step1.spec = mock_job_step1_spec
    mock_job_step1.metadata.name = "multi-step-job-step1"
    mock_job_step1.metadata.labels = {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "multi-step-job",
        JOB_STEP_NAME_LABEL: "step1",
        JOB_USES_PERSISTENT_STORAGE_LABEL: "true",
    }

    # Create mock Kubernetes job for step 2 that is still active
    mock_job_step2_spec = MagicMock()
    mock_job_step2_spec.suspend = False

    mock_job_step2_status = MagicMock()
    mock_job_step2_status.active = 1
    mock_job_step2_status.succeeded = None
    mock_job_step2_status.failed = None
    mock_job_step2_status.completion_time = None
    mock_job_step2_status.conditions = None

    mock_job_step2 = MagicMock()
    mock_job_step2.status = mock_job_step2_status
    mock_job_step2.spec = mock_job_step2_spec
    mock_job_step2.metadata.name = "multi-step-job-step2"
    mock_job_step2.metadata.labels = {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_WORKSPACE_ID_LABEL: "default",
        JOB_ID_LABEL: "multi-step-job",
        JOB_STEP_NAME_LABEL: "step2",
        JOB_USES_PERSISTENT_STORAGE_LABEL: "true",
    }

    # Mock list_namespaced_job to return both jobs
    mock_job_list = [mock_job_step1, mock_job_step2]
    mock_jobv1list = MagicMock()
    mock_jobv1list.items = mock_job_list
    kubernetes_job._batch_v1.list_namespaced_job.return_value = mock_jobv1list

    # Mock the cleanup_job_persistent_storage function to track if it's called
    from nhx.core.jobs.controllers.backends.kubernetes import kubernetes_job as k8s_job_module

    with patch.object(k8s_job_module, "cleanup_workload_persistent_storage") as mock_cleanup_storage:
        # Run cleanup
        kubernetes_job.cleanup_steps()

        # Cleanup must list jobs using the selector that includes JOB_MANAGED_BY so only jobs-controller jobs are cleaned
        list_call = kubernetes_job._batch_v1.list_namespaced_job.call_args
        label_selector = list_call.kwargs["label_selector"]
        expected_selector = ",".join([f"{k}={v}" for k, v in KUBE_JOB_SELECTOR_LABELS.items()])
        assert label_selector == expected_selector
        assert f"{JOB_MANAGED_BY_LABEL}={JOB_MANAGED_BY_JOBS_CONTROLLER}" in label_selector

        # Verify step 1 job was deleted (it's completed and terminal)
        kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()
        assert kubernetes_job._batch_v1.delete_namespaced_job.call_args.kwargs["name"] == "multi-step-job-step1"

        # Verify check_step_is_terminal was called for step 1 (and step 2, but we skip step 2)
        assert kubernetes_job.check_step_is_terminal.call_count >= 1
        kubernetes_job.check_step_is_terminal.assert_any_call(
            job="multi-step-job", step_name="step1", workspace="default", attempt_id=None
        )

        # Verify persistent storage cleanup eligibility was checked for step 1
        kubernetes_job.check_job_persistent_storage_cleanup_allowed.assert_called_once_with(
            job="multi-step-job", step_name="step1", workspace="default", attempt_id=None
        )

        # Verify persistent storage cleanup was NOT called
        # because the job is not terminal yet (step 2 still active)
        mock_cleanup_storage.assert_not_called()


def test_cleanup_steps_proceeds_when_entity_not_found(kubernetes_job):
    """When step/job entities are gone (e.g. workspace deleted) but the backend job is terminal and ours, still clean up.

    check_step_is_terminal returns True when terminal or when the entity is not found (404).
    """
    kubernetes_job._execution_profile_config.cleanup_completed_jobs_immediately = True

    # Simulate entity-not-found: both return True so cleanup proceeds
    kubernetes_job.check_step_is_terminal = MagicMock(return_value=True)

    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False
    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = 1
    mock_job_status.completion_time = datetime.datetime.now(datetime.UTC)
    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    mock_job.metadata.name = "orphan-step-job"
    mock_job.metadata.labels = {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_WORKSPACE_ID_LABEL: "deleted-workspace",
        JOB_ID_LABEL: "orphan-job",
        JOB_STEP_NAME_LABEL: "step1",
    }

    mock_jobv1list = MagicMock()
    mock_jobv1list.items = [mock_job]
    kubernetes_job._batch_v1.list_namespaced_job.return_value = mock_jobv1list

    kubernetes_job.cleanup_steps()

    # Should still delete the backend job and configmap (entity-not-found is treated as "proceed with cleanup")
    kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()
    assert kubernetes_job._batch_v1.delete_namespaced_job.call_args.kwargs["name"] == "orphan-step-job"


def test_cleanup_steps_proceeds_when_job_entity_not_found_with_persistent_storage(kubernetes_job):
    """When job entity is not found (404) but backend job is completed and uses persistent storage, still run full cleanup.

    check_job_persistent_storage_cleanup_allowed returns True when cleanup should proceed.
    """
    kubernetes_job._execution_profile_config.cleanup_completed_jobs_immediately = True
    kubernetes_job._execution_profile_config.storage = MagicMock()
    kubernetes_job._execution_profile_config.storage.pvc_name = "job-storage-pvc"
    kubernetes_job._execution_profile_config.storage.volume_permissions_image = "busybox"

    kubernetes_job.check_step_is_terminal = MagicMock(return_value=True)
    kubernetes_job.check_job_persistent_storage_cleanup_allowed = MagicMock(return_value=True)

    mock_job_spec = MagicMock()
    mock_job_spec.suspend = False
    mock_job_status = MagicMock()
    mock_job_status.active = None
    mock_job_status.succeeded = 1
    mock_job_status.completion_time = datetime.datetime.now(datetime.UTC)
    mock_job = MagicMock()
    mock_job.status = mock_job_status
    mock_job.spec = mock_job_spec
    mock_job.metadata.name = "orphan-job-with-storage"
    mock_job.metadata.labels = {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_WORKSPACE_ID_LABEL: "deleted-workspace",
        JOB_ID_LABEL: "orphan-job",
        JOB_STEP_NAME_LABEL: "step1",
        JOB_USES_PERSISTENT_STORAGE_LABEL: "true",
    }

    mock_jobv1list = MagicMock()
    mock_jobv1list.items = [mock_job]
    kubernetes_job._batch_v1.list_namespaced_job.return_value = mock_jobv1list

    from nhx.core.jobs.controllers.backends.kubernetes import kubernetes_job as k8s_job_module

    with patch.object(k8s_job_module, "cleanup_workload_persistent_storage") as mock_cleanup_storage:
        kubernetes_job.cleanup_steps()

        # Backend job and configmap are deleted
        kubernetes_job._batch_v1.delete_namespaced_job.assert_called_once()
        assert kubernetes_job._batch_v1.delete_namespaced_job.call_args.kwargs["name"] == "orphan-job-with-storage"
        # Persistent storage is also cleaned (job not found is treated as terminal)
        mock_cleanup_storage.assert_called_once()


def test_scheduler_name_applied_to_pod_spec(
    mock_nemo_client,
    kubernetes_client_mock,
    mock_platform_config,
    cpu_execution_provider,
    test_step_pending,
):
    """When scheduler_name is set in the execution profile, it is applied to the pod spec.

    This enables custom schedulers such as KAI Scheduler to be used with Kubernetes Jobs.
    """
    config = KubernetesJobExecutionProfileConfig(
        namespace="test-namespace",
        storage=DEFAULT_STORAGE,
        scheduler_name="kai-scheduler",
        pod_metadata=KubernetesObjectMetadata(
            labels={"kai.scheduler/queue-name": "my-queue"},
        ),
        job_metadata=KubernetesObjectMetadata(
            labels={"kai.scheduler/queue-name": "my-queue"},
        ),
    )
    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.common.load_incluster_config"),
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.common.get_platform_config",
            return_value=mock_platform_config,
        ),
    ):
        backend = CPUKubernetesJobBackend(mock_nemo_client, config, profile_name="default")
        backend._batch_v1 = kubernetes_client_mock["batch_v1"]
        backend._core_v1 = kubernetes_client_mock["core_v1"]
        backend.schedule(cpu_execution_provider, test_step_pending)

    backend._batch_v1.create_namespaced_job.assert_called_once()
    job_body = backend._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert job_body.spec.template.spec.scheduler_name == "kai-scheduler"


def test_scheduler_name_not_set_by_default(
    mock_nemo_client,
    kubernetes_client_mock,
    mock_platform_config,
    cpu_execution_provider,
    test_step_pending,
):
    """When scheduler_name is not configured, the pod spec does not set a custom scheduler.

    This preserves the default Kubernetes scheduler behavior.
    """
    config = KubernetesJobExecutionProfileConfig(
        namespace="test-namespace",
        storage=DEFAULT_STORAGE,
    )
    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.common.load_incluster_config"),
        patch(
            "nhx.core.jobs.controllers.backends.kubernetes.common.get_platform_config",
            return_value=mock_platform_config,
        ),
    ):
        backend = CPUKubernetesJobBackend(mock_nemo_client, config, profile_name="default")
        backend._batch_v1 = kubernetes_client_mock["batch_v1"]
        backend._core_v1 = kubernetes_client_mock["core_v1"]
        backend.schedule(cpu_execution_provider, test_step_pending)

    backend._batch_v1.create_namespaced_job.assert_called_once()
    job_body = backend._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert job_body.spec.template.spec.scheduler_name is None


def _cancellation_step() -> HelixJobStepWithContext:
    return HelixJobStepWithContext(
        id="test-step-id",
        job="test-job-id",
        workspace="default",
        attempt_id="test-job-attempt-id",
        name="test-step",
        fileset="test-logs-fileset",
        step_spec=HelixJobStepSpec(
            name="test-step",
            executor=CPUExecutionProvider(
                provider="cpu", profile="default", container=ContainerSpec(image="test-image")
            ),
            config={},
        ),
    )


def test_cancel_reports_teardown_completion_to_jobs_service(kubernetes_job):
    kubernetes_job.terminate_job = MagicMock()
    kubernetes_job.create_step_update = MagicMock(
        return_value=JobUpdate(status=HelixJobStatus.CANCELLED, status_details={})
    )

    update = kubernetes_job.sync_terminate_job(_cancellation_step(), MagicMock())

    assert update.status == HelixJobStatus.CANCELLED
    kubernetes_job._jobs.update_attempt_step_task.assert_not_called()


def test_cancel_leaves_tasks_alone_while_step_is_still_cancelling(kubernetes_job):
    """A non-terminal pass gets reconciled again; cancelling its tasks now would be premature."""
    kubernetes_job.terminate_job = MagicMock()
    kubernetes_job.create_step_update = MagicMock(
        return_value=JobUpdate(status=HelixJobStatus.CANCELLING, status_details={})
    )

    kubernetes_job.sync_terminate_job(_cancellation_step(), MagicMock())

    kubernetes_job._jobs.update_attempt_step_task.assert_not_called()


def test_cancel_missing_job_revokes_delegations(kubernetes_job, test_step_cancelling):
    kubernetes_job.get_job_by_name = MagicMock(return_value=None)

    with patch.object(kubernetes_job._workload_delegations, "revoke_by_key") as revoke:
        update = kubernetes_job.sync(test_step_cancelling)

    assert update.status == HelixJobStatus.CANCELLED
    revoke.assert_called_once_with(namespace=kubernetes_job.namespace, name=name_for_step(test_step_cancelling))


# ---------------------------------------------------------------------------
# Image-pull backoff
# ---------------------------------------------------------------------------

_KJ = "nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job"
# The decision itself lives in common, shared with the Volcano backend; patch it
# there so these still exercise the real backoff-age and message logic.
_COMMON = "nhx.core.jobs.controllers.backends.kubernetes.common"
_PULL_DETAIL = (
    'Failed to pull image "registry.invalid/nhx-e2e/no-such-image:missing": '
    "failed to resolve reference: dial tcp: lookup registry.invalid: no such host"
)


def _backing_off_pod(reason: str = "ImagePullBackOff") -> PodStatus:
    """A pod held up only by a pull the kubelet keeps retrying."""
    return PodStatus(
        task_id="task-1",
        name="platform-job-step-abc-xyz",
        errors={},
        completed=set(),
        active=set(),
        waiting={"nemo-job-task": reason},
        phase="Pending",
    )


def _pod_details(backoff_age_seconds: float | None):
    """get_pod_details output for a pod that began failing to pull *N* seconds ago."""
    if backoff_age_seconds is None:
        return ({"events": []}, {}, "")
    started = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=backoff_age_seconds)
    events = [
        {
            "type": "Warning",
            "reason": "Failed",
            "message": _PULL_DETAIL,
            "first_timestamp": str(started),
            "last_timestamp": str(datetime.datetime.now(datetime.timezone.utc)),
        },
        {
            "type": "Warning",
            "reason": "Failed",
            "message": "Error: ImagePullBackOff",
            "first_timestamp": str(started),
            "last_timestamp": str(datetime.datetime.now(datetime.timezone.utc)),
        },
    ]
    return ({"events": events}, {"failed": "Error: ImagePullBackOff"}, "")


def _pending_step(step, age_seconds: int = 30) -> None:
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age_seconds)
    step.created_at = old
    step.updated_at = old
    step.status = HelixJobStatus.PENDING


def _sync_with(kubernetes_job, step, pods, details):
    with (
        patch(f"{_COMMON}.list_pod_status", return_value=pods),
        patch(f"{_COMMON}.get_pod_details", return_value=details),
        patch(f"{_KJ}.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_job_by_name", return_value=MagicMock()),
        patch.object(kubernetes_job, "terminate_job") as terminate,
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
        patch.object(kubernetes_job, "sync_pending", return_value=JobUpdate(status=HelixJobStatus.PENDING)),
    ):
        return kubernetes_job._sync(step), terminate


def test_stuck_image_pull_fails_the_step_and_names_the_image(kubernetes_job, test_step_pending):
    """A pull that never succeeds must fail well before ttl_seconds_before_active.

    Regression: ImagePullBackOff is classified recoverable, so such a step used
    to sit in ``pending`` for the full 30-minute scheduling TTL and then report
    a timeout that never mentioned the image.
    """
    ttl = kubernetes_job._execution_profile_config.ttl_seconds_image_pull
    assert ttl < kubernetes_job._execution_profile_config.ttl_seconds_before_active
    _pending_step(test_step_pending)

    update, terminate = _sync_with(kubernetes_job, test_step_pending, [_backing_off_pod()], _pod_details(ttl + 5))

    assert update.status == HelixJobStatus.ERROR
    message = update.error_details["message"]
    assert "ImagePullBackOff" in message
    assert "registry.invalid/nhx-e2e/no-such-image:missing" in message
    assert f"within {ttl}s" in message
    terminate.assert_called_once()


def test_image_pull_ttl_does_not_fire_inside_the_grace_period(kubernetes_job, test_step_pending):
    """A transient registry fault must be given time to clear."""
    ttl = kubernetes_job._execution_profile_config.ttl_seconds_image_pull
    _pending_step(test_step_pending)

    update, terminate = _sync_with(kubernetes_job, test_step_pending, [_backing_off_pod()], _pod_details(ttl - 5))

    assert update.status == HelixJobStatus.PENDING
    terminate.assert_not_called()


def test_slow_scheduling_does_not_consume_the_image_pull_budget(kubernetes_job, test_step_pending):
    """The budget runs from the first failed pull, not from when the step went pending.

    Regression: measuring the step's pending age meant a pod that waited a long
    time to be scheduled had already spent its budget, so its first
    ImagePullBackOff failed it immediately with no grace at all.
    """
    config = kubernetes_job._execution_profile_config
    ttl = config.ttl_seconds_image_pull
    # Long past the pull budget but still inside the scheduling TTL, so this
    # pins the pull budget rather than the one enforce_sync_ttl owns.
    assert ttl < config.ttl_seconds_before_active
    _pending_step(test_step_pending, age_seconds=(ttl + config.ttl_seconds_before_active) // 2)

    update, terminate = _sync_with(kubernetes_job, test_step_pending, [_backing_off_pod()], _pod_details(2))

    assert update.status == HelixJobStatus.PENDING
    terminate.assert_not_called()


def test_image_pull_ttl_ignores_a_step_pending_for_another_reason(kubernetes_job, test_step_pending):
    """Only a backing-off pull is fatal here; other pending states keep their own TTL."""
    unschedulable = _backing_off_pod()
    unschedulable.waiting = {"nemo-job-task": "waiting"}
    _pending_step(test_step_pending)

    update, terminate = _sync_with(kubernetes_job, test_step_pending, [unschedulable], _pod_details(600))

    assert update.status == HelixJobStatus.PENDING
    terminate.assert_not_called()


def test_image_pull_ttl_can_be_disabled(kubernetes_job, test_step_pending):
    """Zero restores the old behaviour: only ttl_seconds_before_active applies."""
    kubernetes_job._execution_profile_config.ttl_seconds_image_pull = 0
    _pending_step(test_step_pending)

    update, terminate = _sync_with(kubernetes_job, test_step_pending, [_backing_off_pod()], _pod_details(6000))

    assert update.status == HelixJobStatus.PENDING
    terminate.assert_not_called()


def test_classify_task_containers_reads_only_the_task_container():
    """A sidecar that keeps running after the task exits must not hold the pause open."""
    task = SimpleNamespace(
        name="nemo-job-task", state=SimpleNamespace(terminated=SimpleNamespace(exit_code=75, finished_at=None))
    )
    sidecar = SimpleNamespace(name="istio-proxy", state=SimpleNamespace(terminated=None))
    pod = SimpleNamespace(status=SimpleNamespace(container_statuses=[sidecar, task], phase="Running"))

    assert classify_task_containers([pod]) == (False, 75)


def _classified_pod(task: int | str) -> SimpleNamespace:
    """A pod whose task exited with ``task``, is ``"running"``, or has no readable status in phase ``task``."""
    if isinstance(task, int):
        return _terminated_task_pod(task)
    if task == "running":
        container = SimpleNamespace(name="nemo-job-task", state=SimpleNamespace(terminated=None))
        return SimpleNamespace(status=SimpleNamespace(container_statuses=[container], phase="Running"))
    return SimpleNamespace(status=SimpleNamespace(container_statuses=None, phase=task))


@pytest.mark.parametrize(
    "tasks,expected",
    [
        pytest.param([0, 0], (False, 0), id="all-exit-0"),
        pytest.param([0, 75], (False, 75), id="0-then-75"),
        pytest.param([75, 0], (False, 75), id="75-then-0"),
        pytest.param([75, 1], (False, 1), id="75-then-failure"),
        pytest.param([1, 75], (False, 1), id="failure-then-75"),
        pytest.param([2, 3], (False, 2), id="first-failure-wins"),
        pytest.param([75, "running"], (True, None), id="75-then-running"),
        pytest.param(["running", 75], (True, None), id="running-then-75"),
        pytest.param([], (False, None), id="no-pods"),
        pytest.param([75, "Failed"], (False, 1), id="75-then-unreadable-failed-pod"),
        pytest.param([0, "Failed"], (False, 1), id="0-then-unreadable-failed-pod"),
        pytest.param([75, "Succeeded"], (False, 75), id="75-then-unreadable-succeeded-pod"),
        pytest.param([75, "Pending"], (True, None), id="75-then-unstarted-pod"),
    ],
)
def test_classify_task_containers(tasks: list[int | str], expected: tuple[bool, int | None]):
    assert classify_task_containers([_classified_pod(task) for task in tasks]) == expected


def test_last_task_exit_time_is_the_latest_task_exit():
    first = datetime.datetime(2026, 10, 19, 12, 0, tzinfo=datetime.timezone.utc)
    last = first + datetime.timedelta(seconds=30)
    pods = [_terminated_task_pod(75, finished_at=last), _terminated_task_pod(75, finished_at=first)]

    assert last_task_exit_time(pods) == last


@pytest.mark.parametrize(
    "pods",
    [
        pytest.param([], id="no-pods"),
        pytest.param([_terminated_task_pod(75)], id="no-exit-time"),
        pytest.param(
            [
                _terminated_task_pod(75, finished_at=datetime.datetime(2026, 10, 19, tzinfo=datetime.timezone.utc)),
                _classified_pod("Failed"),
            ],
            id="a-pod-without-task-status",
        ),
    ],
)
def test_last_task_exit_time_is_unknown_unless_every_task_has_one(pods):
    assert last_task_exit_time(pods) is None


def _step_with_network(step: HelixJobStepWithContext) -> HelixJobStepWithContext:
    step = step.model_copy(deep=True)
    assert step.step_spec is not None
    step.step_spec.network = StepNetwork(
        ingress=[StepIngressRule(job_id_label="nemo-rl-job-id", tcp_ports=[8000, 51234])]
    )
    return step


def test_build_step_network_policy_requires_declared_network(test_step_pending):
    assert build_step_network_policy(test_step_pending) is None


def test_build_step_network_policy_limits_peers_to_declared_ports(test_step_pending):
    policy = build_step_network_policy(_step_with_network(test_step_pending))

    assert policy is not None
    assert policy.metadata.name == name_for_step(test_step_pending)
    assert policy.metadata.labels[JOB_MANAGED_BY_LABEL] == JOB_MANAGED_BY_JOBS_CONTROLLER
    assert policy.spec.policy_types == ["Ingress"]
    assert policy.spec.pod_selector.match_labels == {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_ID_LABEL: "test-job-id",
        JOB_UID_LABEL: "platform-job-test-uid",
        JOB_STEP_ID_LABEL: "test-step-id",
    }
    same_job, sandboxes = policy.spec.ingress
    assert same_job.ports is None
    # Peers by the job's entity id, not its name: a same-named job in another workspace shares the name.
    assert same_job._from[0].pod_selector.match_labels == {
        JOB_MANAGED_BY_LABEL: JOB_MANAGED_BY_JOBS_CONTROLLER,
        JOB_UID_LABEL: "platform-job-test-uid",
    }
    assert sandboxes._from[0].pod_selector.match_labels == {"nemo-rl-job-id": "platform-job-test-uid"}
    assert sandboxes._from[0].namespace_selector is None
    ranged = _step_with_network(test_step_pending)
    ranged.step_spec.network.ingress[0].tcp_port_ranges = [TcpPortRange(low=3000, high=4998)]
    ranged_policy = build_step_network_policy(ranged)
    ranged_ports = [(p.protocol, p.port, p.end_port) for p in ranged_policy.spec.ingress[1].ports]
    assert ranged_ports[:2] == [("TCP", 8000, None), ("TCP", 51234, None)]
    enumerated = ranged_ports[2:]
    assert enumerated[0] == ("TCP", 3000, None)
    assert enumerated[-1] == ("TCP", 4998, None)
    assert len(enumerated) == 4998 - 3000 + 1
    assert all(protocol == "TCP" and end_port is None for protocol, _, end_port in enumerated)
    assert [(p.protocol, p.port, p.end_port) for p in sandboxes.ports] == [
        ("TCP", 8000, None),
        ("TCP", 51234, None),
    ]


def test_schedule_creates_network_policy_before_job_and_hands_it_to_the_job(
    kubernetes_job, cpu_execution_provider, test_step_pending
):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    calls = MagicMock()
    kubernetes_job._networking_v1 = calls.networking
    kubernetes_job._batch_v1 = calls.batch
    calls.batch.create_namespaced_job.return_value = client.V1Job(metadata=client.V1ObjectMeta(uid="job-uid"))

    kubernetes_job.schedule(cpu_execution_provider, _step_with_network(test_step_pending))

    order = [
        c[0]
        for c in calls.mock_calls
        if c[0] in ("networking.create_namespaced_network_policy", "batch.create_namespaced_job")
    ]
    assert order == ["networking.create_namespaced_network_policy", "batch.create_namespaced_job"]
    patch_kwargs = calls.networking.patch_namespaced_network_policy.call_args.kwargs
    assert patch_kwargs["name"] == name_for_step(test_step_pending)
    (owner,) = patch_kwargs["body"]["metadata"]["ownerReferences"]
    assert (owner["apiVersion"], owner["kind"], owner["uid"]) == ("batch/v1", "Job", "job-uid")
    assert owner["controller"] is True
    assert owner["blockOwnerDeletion"] is True
    calls.networking.delete_namespaced_network_policy.assert_not_called()


def test_schedule_removes_network_policy_when_kubernetes_job_creation_fails(
    kubernetes_job, cpu_execution_provider, test_step_pending
):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    kubernetes_job._batch_v1.create_namespaced_job.side_effect = ApiException(status=500)

    with pytest.raises(ApiException):
        kubernetes_job.schedule(cpu_execution_provider, _step_with_network(test_step_pending))

    kubernetes_job._networking_v1.delete_namespaced_network_policy.assert_called_once_with(
        name=name_for_step(test_step_pending), namespace="test-namespace"
    )


def test_schedule_keeps_the_job_creation_error_when_policy_cleanup_fails(
    kubernetes_job, cpu_execution_provider, test_step_pending
):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    kubernetes_job._batch_v1.create_namespaced_job.side_effect = ApiException(status=422)
    kubernetes_job._networking_v1.delete_namespaced_network_policy.side_effect = ApiException(status=500)

    with pytest.raises(ApiException) as raised:
        kubernetes_job.schedule(cpu_execution_provider, _step_with_network(test_step_pending))

    assert raised.value.status == 422


def test_build_step_network_policy_fails_closed_without_a_job_id(test_step_pending):
    step = _step_with_network(test_step_pending)
    step.job_id = None

    with pytest.raises(FailedToScheduleError, match="no job ID"):
        build_step_network_policy(step)


def test_schedule_fails_closed_when_network_policy_cannot_be_created(
    kubernetes_job, cpu_execution_provider, test_step_pending
):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    kubernetes_job._networking_v1.create_namespaced_network_policy.side_effect = ApiException(status=403)

    with pytest.raises(FailedToScheduleError):
        kubernetes_job.schedule(cpu_execution_provider, _step_with_network(test_step_pending))

    kubernetes_job._batch_v1.create_namespaced_job.assert_not_called()


def test_create_step_network_policy_recreates_a_leftover_policy(test_step_pending):
    networking_v1 = MagicMock()
    networking_v1.create_namespaced_network_policy.side_effect = [ApiException(status=409), None]

    name = create_step_network_policy(networking_v1, "test-namespace", _step_with_network(test_step_pending))

    networking_v1.delete_namespaced_network_policy.assert_called_once_with(name=name, namespace="test-namespace")
    assert networking_v1.create_namespaced_network_policy.call_count == 2
    networking_v1.replace_namespaced_network_policy.assert_not_called()


def test_create_step_network_policy_fails_closed_when_leftover_cannot_be_removed(test_step_pending):
    networking_v1 = MagicMock()
    networking_v1.create_namespaced_network_policy.side_effect = ApiException(status=409)
    networking_v1.delete_namespaced_network_policy.side_effect = ApiException(status=403)

    with pytest.raises(FailedToScheduleError):
        create_step_network_policy(networking_v1, "test-namespace", _step_with_network(test_step_pending))


def test_schedule_ignores_declared_network_when_profile_disables_policies(
    kubernetes_job, cpu_execution_provider, test_step_pending
):
    kubernetes_job._networking_v1 = MagicMock()

    kubernetes_job.schedule(cpu_execution_provider, _step_with_network(test_step_pending))

    kubernetes_job._networking_v1.create_namespaced_network_policy.assert_not_called()
    kubernetes_job._batch_v1.create_namespaced_job.assert_called_once()


@pytest.mark.parametrize("enabled", [True, False])
def test_terminate_job_deletes_network_policy_only_when_enabled(kubernetes_job, test_step_pending, enabled):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = enabled
    kubernetes_job._networking_v1 = MagicMock()

    kubernetes_job.terminate_job(_kubernetes_job_for_step(test_step_pending))

    delete = kubernetes_job._networking_v1.delete_namespaced_network_policy
    if enabled:
        delete.assert_called_once_with(name=name_for_step(test_step_pending), namespace="test-namespace")
    else:
        delete.assert_not_called()


def test_finished_step_deletes_its_network_policy(kubernetes_job, test_step_pending):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    finished = _kubernetes_job_for_step(
        test_step_pending,
        status=client.V1JobStatus(
            succeeded=1,
            completion_time=datetime.datetime.now(datetime.timezone.utc),
        ),
    )

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.create_step_update(test_step_pending, finished)

    assert update.status == HelixJobStatus.COMPLETED
    kubernetes_job._networking_v1.delete_namespaced_network_policy.assert_called_once_with(
        name=name_for_step(test_step_pending), namespace="test-namespace"
    )


def test_running_step_keeps_its_network_policy(kubernetes_job, test_step_pending):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    kubernetes_job._core_v1.list_namespaced_pod.return_value = SimpleNamespace(
        items=[_kubernetes_pod("pod-1", phase="Running")]
    )

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.create_step_update(test_step_pending, _kubernetes_job_for_step(test_step_pending))

    assert update.status == HelixJobStatus.ACTIVE
    kubernetes_job._networking_v1.delete_namespaced_network_policy.assert_not_called()


def test_errored_step_keeps_its_network_policy_while_a_pod_is_running(kubernetes_job, test_step_pending):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    failed = _kubernetes_pod("failed", phase="Failed")
    failed.status.container_statuses[0].state.terminated = client.V1ContainerStateTerminated(
        exit_code=1, reason="Error"
    )
    kubernetes_job._core_v1.list_namespaced_pod.return_value = SimpleNamespace(
        items=[failed, _kubernetes_pod("running", phase="Running")]
    )

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.create_step_update(test_step_pending, _kubernetes_job_for_step(test_step_pending))

    assert update.status == HelixJobStatus.ERROR
    kubernetes_job._networking_v1.delete_namespaced_network_policy.assert_not_called()


def test_task_error_keeps_the_network_policy_while_the_job_is_active(kubernetes_job, test_step_pending):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    kubernetes_job._core_v1.list_namespaced_pod.return_value = SimpleNamespace(
        items=[_kubernetes_pod("running", phase="Running")]
    )

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=True),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.create_step_update(test_step_pending, _kubernetes_job_for_step(test_step_pending))

    assert update.status == HelixJobStatus.ERROR
    kubernetes_job._networking_v1.delete_namespaced_network_policy.assert_not_called()


def test_failed_kubernetes_job_deletes_its_network_policy(kubernetes_job, test_step_pending):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    failed = _kubernetes_job_for_step(
        test_step_pending,
        status=client.V1JobStatus(
            failed=1,
            conditions=[client.V1JobCondition(type="Failed", status="True", message="BackoffLimitExceeded")],
        ),
    )

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.create_step_update(test_step_pending, failed)

    assert update.status == HelixJobStatus.ERROR
    kubernetes_job._networking_v1.delete_namespaced_network_policy.assert_called_once_with(
        name=name_for_step(test_step_pending), namespace="test-namespace"
    )


def test_cancelled_step_deletes_its_network_policy(kubernetes_job, test_step_pending):
    kubernetes_job._execution_profile_config.step_network_policies_enabled = True
    kubernetes_job._networking_v1 = MagicMock()
    kubernetes_job._core_v1.list_namespaced_pod.return_value = SimpleNamespace(items=[])
    cancelling = test_step_pending.model_copy(update={"status": HelixJobStatus.CANCELLING})

    with (
        patch("nhx.core.jobs.controllers.backends.kubernetes.kubernetes_job.update_all_tasks", return_value=False),
        patch.object(kubernetes_job, "get_kube_job_events", return_value=[]),
    ):
        update = kubernetes_job.create_step_update(cancelling, _kubernetes_job_for_step(cancelling))

    assert update.status == HelixJobStatus.CANCELLED
    kubernetes_job._networking_v1.delete_namespaced_network_policy.assert_called_once_with(
        name=name_for_step(cancelling), namespace="test-namespace"
    )


@pytest.mark.parametrize("status", [403, 404])
def test_delete_step_network_policy_tolerates_denied_and_missing_policies(status):
    networking_v1 = MagicMock()
    networking_v1.delete_namespaced_network_policy.side_effect = ApiException(status=status)

    delete_step_network_policy(networking_v1, "test-namespace", "step")

    networking_v1.read_namespaced_network_policy.assert_not_called()


def test_delete_step_network_policy_raises_other_errors():
    networking_v1 = MagicMock()
    networking_v1.delete_namespaced_network_policy.side_effect = ApiException(status=500)

    with pytest.raises(ApiException):
        delete_step_network_policy(networking_v1, "test-namespace", "step")


def test_image_digest_comes_from_the_task_container():
    sidecar = SimpleNamespace(name="istio-proxy", image_id="sha256:proxy")
    task = SimpleNamespace(name="nemo-job-task", image_id="sha256:training")
    pod = SimpleNamespace(status=SimpleNamespace(container_statuses=[sidecar, task]))

    assert first_task_image_id([pod]) == "sha256:training"


@pytest.mark.parametrize("immediate", [False, True])
@pytest.mark.parametrize(
    "platform_status",
    [
        HelixJobStatus.CANCELLED,
        HelixJobStatus.PENDING,
        HelixJobStatus.ACTIVE,
        HelixJobStatus.ERROR,
        HelixJobStatus.COMPLETED,
    ],
)
def test_cleanup_unfinished_job_only_for_cancelled_step(kubernetes_job, test_step_pending, immediate, platform_status):
    step = test_step_pending.model_copy(update={"status": platform_status})
    job = _kubernetes_job_for_step(step)
    kubernetes_job._execution_profile_config.cleanup_completed_jobs_immediately = immediate
    progress = MagicMock()
    with (
        patch.object(kubernetes_job, "get_kubernetes_job_list_by_labels", return_value=[job]),
        patch.object(kubernetes_job, "get_step_safe", return_value=step) as lookup,
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        kubernetes_job.cleanup_steps(progress)
    assert terminate.call_count == (1 if platform_status == HelixJobStatus.CANCELLED else 0)
    lookup.assert_called_once_with(
        job=step.job, step_name=step.name, workspace=step.workspace, attempt_id=step.attempt_id
    )
    assert progress.called


@pytest.mark.parametrize(
    "reason",
    [
        "missing-attempt",
        "missing-step-id",
        "unmanaged",
        "other-type",
        "missing-record",
        "different-step",
        "unavailable",
    ],
)
def test_cancelled_cleanup_preserves_uncertain_identity(kubernetes_job, test_step_pending, reason):
    step = test_step_pending.model_copy(update={"status": HelixJobStatus.CANCELLED})
    job = _kubernetes_job_for_step(step)
    if reason == "missing-attempt":
        del job.metadata.labels["nhx.nvidia.com/job_attempt_id"]
    elif reason == "missing-step-id":
        del job.metadata.labels[JOB_STEP_ID_LABEL]
    elif reason == "unmanaged":
        job.metadata.labels[JOB_MANAGED_BY_LABEL] = "other"
    elif reason == "other-type":
        job.metadata.labels[JOB_TYPE_LABEL] = JOB_TYPE_STORAGE_CLEANUP
    response = None if reason == "missing-record" else step
    if reason == "different-step":
        response = step.model_copy(update={"id": "different-step"})
    with (
        patch.object(kubernetes_job, "get_kubernetes_job_list_by_labels", return_value=[job]),
        patch.object(kubernetes_job, "get_step_safe", return_value=response) as lookup,
        patch.object(kubernetes_job, "terminate_job") as terminate,
    ):
        if reason == "unavailable":
            lookup.side_effect = NemoClientError("platform unavailable")
        kubernetes_job.cleanup_steps()
    terminate.assert_not_called()


def test_cancelled_cleanup_rotates_past_active_prefix(kubernetes_job, test_step_pending):
    steps = [
        test_step_pending.model_copy(
            update={
                "id": f"id-{i:02}",
                "name": f"step-{i:02}",
                "status": HelixJobStatus.CANCELLED if i >= CANCELLED_WORKLOAD_BATCH_SIZE else HelixJobStatus.ACTIVE,
            }
        )
        for i in range(2 * CANCELLED_WORKLOAD_BATCH_SIZE)
    ]
    workloads = {step.id: common_labels_for_step(step) for step in steps}
    by_step = {step.name: step for step in steps}
    with patch.object(kubernetes_job, "get_step_safe", side_effect=lambda **kw: by_step[kw["step_name"]]) as lookup:
        assert list(kubernetes_job.cancelled_step_workloads(workloads)) == []
        assert lookup.call_count == CANCELLED_WORKLOAD_BATCH_SIZE
        assert list(kubernetes_job.cancelled_step_workloads(workloads)) == [
            step.id for step in steps[CANCELLED_WORKLOAD_BATCH_SIZE:]
        ]
        assert lookup.call_count == 2 * CANCELLED_WORKLOAD_BATCH_SIZE
        assert list(kubernetes_job.cancelled_step_workloads(workloads)) == []


def test_cancelled_cleanup_budget_resumes_next_workload(kubernetes_job, test_step_pending):
    first = test_step_pending.model_copy(update={"id": "a", "name": "first", "status": HelixJobStatus.CANCELLED})
    second = first.model_copy(update={"id": "b", "name": "second"})
    workloads = {step.id: common_labels_for_step(step) for step in [first, second]}
    with patch("nhx.core.jobs.controllers.backends.base.monotonic", return_value=100.0) as clock:

        def lookup(**kwargs):
            clock.return_value += 3
            return first if kwargs["step_name"] == "first" else second

        with patch.object(kubernetes_job, "get_step_safe", side_effect=lookup):
            assert list(kubernetes_job.cancelled_step_workloads(workloads)) == ["a"]
            assert list(kubernetes_job.cancelled_step_workloads(workloads)) == ["b"]


def test_step_pods_carry_the_jobs_uid_but_are_not_found_by_it(
    kubernetes_job, cpu_execution_provider, test_step_pending
):
    """Network policy peers match the uid; the controller still finds pods an older controller made without it."""
    kubernetes_job.schedule(cpu_execution_provider, test_step_pending)

    job_body = kubernetes_job._batch_v1.create_namespaced_job.call_args.kwargs["body"]
    assert job_body.spec.template.metadata.labels[JOB_UID_LABEL] == "platform-job-test-uid"
    assert JOB_UID_LABEL not in common_labels_for_step(test_step_pending)
