# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mocked docker client tests for DockerDeploymentBackend."""

from __future__ import annotations

import io
import socket
import tarfile
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from backends.docker.docker_helpers import (
    config_files_config,
    container_attrs,
    lora_config,
    published_port_config,
    sample_config,
)
from docker.errors import APIError, DockerException, NotFound
from nemo_deployments_plugin.backends.base import BackendStatusUpdate, MissingBackendDependencyError
from nemo_deployments_plugin.backends.docker import ports as ports_mod
from nemo_deployments_plugin.backends.docker.backend import (
    _PORT_CONFLICT_ATTEMPTS,
    _PORT_CONFLICT_MARKER,
    DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL,
    DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL,
    DockerDeploymentBackend,
)
from nemo_deployments_plugin.backends.docker.config import DEFAULT_WORKLOAD_TOKEN_WRITER_IMAGE
from nemo_deployments_plugin.backends.labels import (
    BACKOFF_LIMIT_LABEL,
    CONFIG_NAME_LABEL,
    CONTAINER_ROLE_LABEL,
    CONTAINER_ROLE_SERVER,
    DEFAULT_RESOURCE_SCOPE,
    DEPLOYMENT_NAME_LABEL,
    DEPLOYMENT_WORKSPACE_LABEL,
    MANAGED_BY_KEY,
    RESOURCE_SCOPE_LABEL,
    RESTART_POLICY_LABEL,
    companion_container_name,
    container_name,
    deployment_key,
    volume_identity_labels,
)
from nemo_deployments_plugin.constants import MANAGED_BY_LABEL
from nemo_deployments_plugin.entities import Deployment, DeploymentConfig, WorkloadIdentitySpec
from nemo_deployments_plugin.types import RestartPolicy
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.auth.workload_delegations import (
    WorkloadDelegationEntity,
    WorkloadDelegationLookupScope,
    WorkloadDelegationScope,
    WorkloadDelegationStore,
    WorkloadDelegationValidationError,
    create_opaque_docker_proof_token,
    parse_opaque_docker_proof_token,
    verify_opaque_docker_proof_token_hash,
)
from nemo_helix_plugin.auth.workload_identity import (
    WORKLOAD_IDENTITY_TOKEN_FILE_PATH,
    WORKLOAD_IDENTITY_VOLUME_PATH,
    build_docker_opaque_workload_delegation,
    build_token_archive,
)
from nemo_helix_plugin.capabilities import ProbeResult
from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR
from nemo_helix_plugin.entity_client import NemoEntityNotFoundError
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout
from urllib3 import HTTPConnectionPool
from urllib3.exceptions import ReadTimeoutError


def _workload_auth_context() -> AuthContext:
    return AuthContext(
        principal_id="user:alice",
        principal_email="alice@example.com",
        principal_groups=["research"],
    )


def _workload_identity_config(*, token_expiration_seconds: int = 900) -> DeploymentConfig:
    return sample_config().model_copy(
        update={
            "workload_identity": WorkloadIdentitySpec(
                enabled=True,
                workloadKind="agent_deployment",
                workloadId="logical-srv",
                tokenExpirationSeconds=token_expiration_seconds,
            )
        }
    )


def _workload_store() -> MagicMock:
    store = MagicMock()

    def save(entity: WorkloadDelegationEntity, *, require_opaque_subject_token_hash: bool) -> WorkloadDelegationEntity:
        saved = entity.model_copy()
        saved._id = f"grant-{entity.workload_generation}"
        return saved

    store.bind_docker_container = AsyncMock()
    store.adopt_docker_deployment = AsyncMock(
        side_effect=lambda grant, **kwargs: grant.model_copy(
            update={"deployment_id": kwargs["deployment_id"], "docker_container_id": kwargs["container_id"]}
        )
    )
    store.register = AsyncMock(side_effect=save)
    store.revoke_by_id = AsyncMock()
    store.revoke_by_workload = AsyncMock(return_value=None)
    store.list_by_workload = AsyncMock(return_value=[])
    store.renew = AsyncMock()
    return store


def _saved_deployment() -> Deployment:
    deployment = Deployment(name="srv", workspace="default", deployment_config="cfg1").with_auth_context(
        _workload_auth_context()
    )
    deployment._created_at = datetime.now(timezone.utc) - timedelta(hours=1)
    deployment._id = "current-deployment-id"
    return deployment


def _identity_container(
    backend: DockerDeploymentBackend, *, role: str = CONTAINER_ROLE_SERVER, legacy: bool = False
) -> MagicMock:
    volume = backend._workload_identity_volume_name(
        workspace="default", name="srv", role=role, grant_id=None if legacy else f"grant-{role}"
    )
    labels = {
        MANAGED_BY_KEY: MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
        CONFIG_NAME_LABEL: "cfg1",
        CONTAINER_ROLE_LABEL: role,
        DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL: volume,
    }
    return MagicMock(
        id=f"container-{role}",
        status="running",
        labels=labels,
        attrs={
            "Mounts": [{"Type": "volume", "Name": volume, "Destination": WORKLOAD_IDENTITY_VOLUME_PATH, "RW": False}]
        },
    )


def test_workload_identity_volume_names_include_the_full_grant_id(docker_backend: DockerDeploymentBackend) -> None:
    params = {"workspace": "default", "name": "srv", "role": CONTAINER_ROLE_SERVER}
    assert docker_backend._workload_identity_volume_name(**params, grant_id="grant-AbC123") == "dep-wi-grant-AbC123"
    assert docker_backend._workload_identity_volume_name(**params, grant_id="grant-aBc123") == "dep-wi-grant-aBc123"


def _docker_workload_delegation(*, expires_in_seconds: int) -> WorkloadDelegationEntity:
    delegation, _ = build_docker_opaque_workload_delegation(
        scope=WorkloadDelegationScope(
            workload_workspace="default",
            workload_kind="agent_deployment",
            workload_instance_id=deployment_key("default", "srv"),
            workload_claim_id="logical-srv",
        ),
        workload_audience="nemo-helix",
        workload_generation=CONTAINER_ROLE_SERVER,
        auth_context=_workload_auth_context(),
        ttl_seconds_active=900,
    )
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)
    saved = delegation.model_copy(update={"expires_at": expires_at})
    saved._created_at = datetime.now(timezone.utc)
    saved._id = "grant-server"
    return saved


def test_init_raises_missing_dependency_when_docker_daemon_unavailable(mock_client: MagicMock) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch(
            "nemo_deployments_plugin.backends.docker.backend._docker_from_env",
            side_effect=DockerException("Error while fetching server API version"),
        ),
    ):
        with pytest.raises(MissingBackendDependencyError, match="Docker daemon is unavailable"):
            DockerDeploymentBackend(mock_client, {"docker_timeout": 5, "pull_images": False})


def test_init_raises_missing_dependency_when_docker_ping_fails(mock_client: MagicMock) -> None:
    client = MagicMock()
    client.ping.side_effect = RequestsConnectionError("Connection refused")
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=client),
    ):
        with pytest.raises(MissingBackendDependencyError, match="Docker daemon is unavailable"):
            DockerDeploymentBackend(mock_client, {"docker_timeout": 5, "pull_images": False})


@pytest.mark.asyncio
async def test_create_deployment_starts_container(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    mock_docker_client.containers.create.assert_called_once()
    mock_entities.get.assert_awaited()


@pytest.mark.asyncio
async def test_create_deployment_mounts_executor_additional_volumes(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {
                "docker_timeout": 60,
                "pull_images": False,
                "additional_volume_mounts": [
                    {
                        "volume_name": "gateway-tls",
                        "mount_path": "/etc/nhx/gateway-tls",
                        "read_only": True,
                    }
                ],
            },
        )

    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    update = await backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    _, create_kwargs = mock_docker_client.containers.create.call_args
    assert create_kwargs["volumes"]["gateway-tls"] == {"bind": "/etc/nhx/gateway-tls", "mode": "ro"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bind_fails", [False, True])
async def test_create_deployment_injects_workload_identity_volume_and_delegation(
    bind_fails: bool,
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    config = _workload_identity_config()
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store
    if bind_fails:
        workload_store.bind_docker_container.side_effect = RuntimeError("grant changed")
    writer = AsyncMock()
    mock_entities.get.side_effect = [config, _saved_deployment()]
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")
    mock_docker_client.volumes.get.side_effect = NotFound("missing")

    with (
        patch(
            "nemo_deployments_plugin.backends.workload_identity.is_workload_identity_token_exchange_enabled",
            return_value=True,
        ),
        patch.object(docker_backend, "_write_workload_identity_subject_token", writer),
    ):
        update = await docker_backend.create_deployment(
            workspace="default",
            name="srv",
            config_name="cfg1",
            labels={"managed-by": MANAGED_BY_LABEL},
            backend_config={},
            auth_context=_workload_auth_context(),
        )

    if bind_fails:
        assert update.status == "FAILED"
        mock_docker_client.containers.create.return_value.start.assert_not_called()
        mock_docker_client.containers.create.return_value.remove.assert_called_once_with(force=True)
        workload_store.revoke_by_id.assert_awaited_once_with("grant-server")
        return
    assert update.status == "STARTING"
    volume_name = docker_backend._workload_identity_volume_name(
        workspace="default",
        name="srv",
        role=CONTAINER_ROLE_SERVER,
        grant_id="grant-server",
    )
    mock_docker_client.volumes.create.assert_called_once()
    assert mock_docker_client.volumes.create.call_args.kwargs["name"] == volume_name
    volume_labels = mock_docker_client.volumes.create.call_args.kwargs["labels"]
    assert volume_labels[DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL] == WORKLOAD_IDENTITY_TOKEN_FILE_PATH
    assert volume_labels[DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL] == volume_name
    _, create_kwargs = mock_docker_client.containers.create.call_args
    assert create_kwargs["environment"][WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR] == WORKLOAD_IDENTITY_TOKEN_FILE_PATH
    assert create_kwargs["volumes"][volume_name] == {"bind": WORKLOAD_IDENTITY_VOLUME_PATH, "mode": "ro"}
    assert create_kwargs["labels"][CONTAINER_ROLE_LABEL] == CONTAINER_ROLE_SERVER
    workload_store.bind_docker_container.assert_awaited_once_with("grant-server", "abc123")
    assert workload_store.register.await_args.args[0].deployment_id == "current-deployment-id"
    writer.assert_awaited_once()
    workload_store.register.assert_awaited_once()
    delegation = workload_store.register.await_args.args[0]
    assert delegation.workload_workspace == "default"
    assert delegation.workload_kind == "agent_deployment"
    assert delegation.workload_id == deployment_key("default", "srv")
    assert delegation.workload_claim_id == "logical-srv"
    assert delegation.workload_generation == CONTAINER_ROLE_SERVER
    assert delegation.workload_subject == delegation.name
    assert delegation.opaque_subject_token_hash
    assert delegation.auth_context == _workload_auth_context()
    assert workload_store.register.await_args.kwargs["require_opaque_subject_token_hash"] is True


@pytest.mark.asyncio
async def test_create_deployment_uses_workload_identity_token_ttl(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    config = _workload_identity_config(token_expiration_seconds=1200)
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store
    mock_docker_client.volumes.get.side_effect = NotFound("missing")

    with (
        patch(
            "nemo_deployments_plugin.backends.workload_identity.is_workload_identity_token_exchange_enabled",
            return_value=True,
        ),
        patch.object(docker_backend, "_write_workload_identity_subject_token", AsyncMock()),
    ):
        before = datetime.now(timezone.utc) + timedelta(seconds=1500)
        await docker_backend._prepare_workload_identity_for_container(
            deployment_id="current-deployment-id",
            workspace="default",
            deployment_name="srv",
            config=config,
            role=CONTAINER_ROLE_SERVER,
            base_labels={MANAGED_BY_KEY: MANAGED_BY_LABEL},
            auth_context=_workload_auth_context(),
        )
        after = datetime.now(timezone.utc) + timedelta(seconds=1500)

    delegation = workload_store.register.await_args.args[0]
    assert before <= delegation.expires_at <= after


@pytest.mark.asyncio
async def test_create_deployment_automatically_mounts_workload_identity_on_auth_proxy_sidecar(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    config = _workload_identity_config().model_copy(
        update={
            "auth_proxy_sidecar": False,
            "workload_identity": None,
        }
    )
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store
    mock_entities.get.side_effect = [config, _saved_deployment()]
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.side_effect = [MagicMock(id="server123"), MagicMock(id="proxy123")]
    mock_docker_client.volumes.get.side_effect = NotFound("missing")

    with (
        patch("nemo_deployments_plugin.auth_proxy.platform_auth_enabled", return_value=True),
        patch("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", return_value=True),
        patch("nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", return_value=True),
        patch(
            "nemo_deployments_plugin.backends.workload_identity.is_workload_identity_token_exchange_enabled",
            return_value=True,
        ),
        patch.object(docker_backend, "_write_workload_identity_subject_token", AsyncMock()),
    ):
        update = await docker_backend.create_deployment(
            workspace="default",
            name="srv",
            config_name="cfg1",
            labels={"managed-by": MANAGED_BY_LABEL},
            backend_config={},
            auth_context=_workload_auth_context(),
        )

    assert update.status == "STARTING"
    assert workload_store.register.await_count == 2
    assert mock_docker_client.volumes.create.call_count == 2
    sidecar_kwargs = mock_docker_client.containers.create.call_args_list[1].kwargs
    assert sidecar_kwargs["labels"][CONTAINER_ROLE_LABEL] == "auth-proxy"
    assert sidecar_kwargs["labels"][DOCKER_WORKLOAD_IDENTITY_TOKEN_FILE_LABEL] == WORKLOAD_IDENTITY_TOKEN_FILE_PATH
    assert DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL in sidecar_kwargs["labels"]
    assert sidecar_kwargs["environment"][WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR] == WORKLOAD_IDENTITY_TOKEN_FILE_PATH
    assert any(binding["bind"] == WORKLOAD_IDENTITY_VOLUME_PATH for binding in sidecar_kwargs["volumes"].values())


@pytest.mark.asyncio
async def test_prepare_workload_identity_scopes_shared_workload_id_by_deployment(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    config = _workload_identity_config()
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store
    writer = AsyncMock()
    mock_docker_client.volumes.get.side_effect = NotFound("missing")

    with (
        patch(
            "nemo_deployments_plugin.backends.workload_identity.is_workload_identity_token_exchange_enabled",
            return_value=True,
        ),
        patch.object(docker_backend, "_write_workload_identity_subject_token", writer),
    ):
        await docker_backend._prepare_workload_identity_for_container(
            deployment_id="current-deployment-id",
            workspace="default",
            deployment_name="srv-a",
            config=config,
            role=CONTAINER_ROLE_SERVER,
            base_labels={MANAGED_BY_KEY: MANAGED_BY_LABEL},
            auth_context=_workload_auth_context(),
        )
        await docker_backend._prepare_workload_identity_for_container(
            deployment_id="current-deployment-id",
            workspace="default",
            deployment_name="srv-b",
            config=config,
            role=CONTAINER_ROLE_SERVER,
            base_labels={MANAGED_BY_KEY: MANAGED_BY_LABEL},
            auth_context=_workload_auth_context(),
        )

    delegations = [call.args[0] for call in workload_store.register.await_args_list]
    assert [delegation.workload_id for delegation in delegations] == [
        deployment_key("default", "srv-a"),
        deployment_key("default", "srv-b"),
    ]
    assert [delegation.workload_claim_id for delegation in delegations] == ["logical-srv", "logical-srv"]
    assert delegations[0].name != delegations[1].name
    assert writer.await_count == 2


@pytest.mark.asyncio
async def test_create_one_shot_recreate_cleans_prior_workload_identity_before_register(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    config = _workload_identity_config().model_copy(update={"restart_policy": "Never"})
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store
    existing = MagicMock()
    existing.status = "exited"
    existing.labels = {
        MANAGED_BY_KEY: MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        CONFIG_NAME_LABEL: "cfg1",
        RESTART_POLICY_LABEL: "Never",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    order: list[str] = []

    async def revoke_by_workload(
        scope: WorkloadDelegationLookupScope,
    ) -> None:
        order.append("revoke")

    def list_volumes(*, filters: dict[str, list[str]]) -> list[MagicMock]:
        order.append("cleanup-volumes")
        return []

    async def register_delegation(
        delegation: WorkloadDelegationEntity,
        *,
        require_opaque_subject_token_hash: bool,
    ) -> WorkloadDelegationEntity:
        order.append("register")
        saved = delegation.model_copy()
        saved._id = "workload-delegation-test"
        return saved

    workload_store.revoke_by_workload.side_effect = revoke_by_workload
    workload_store.register.side_effect = register_delegation
    mock_entities.get.side_effect = [config, _saved_deployment()]
    mock_docker_client.containers.get.return_value = existing
    mock_docker_client.containers.create.return_value = _one_shot_server_container(
        restart_policy="Never",
        exit_code=0,
    )
    mock_docker_client.volumes.get.side_effect = NotFound("missing")
    mock_docker_client.volumes.list.side_effect = list_volumes

    with (
        patch(
            "nemo_deployments_plugin.backends.workload_identity.is_workload_identity_token_exchange_enabled",
            return_value=True,
        ),
        patch.object(docker_backend, "_write_workload_identity_subject_token", AsyncMock()),
    ):
        update = await docker_backend.create_deployment(
            workspace="default",
            name="srv",
            config_name="cfg1",
            labels={"managed-by": MANAGED_BY_LABEL},
            backend_config={},
            auth_context=_workload_auth_context(),
        )

    assert update.status == "SUCCEEDED"
    existing.remove.assert_called_once_with(force=True)
    assert workload_store.revoke_by_workload.await_args_list[0].args == (
        WorkloadDelegationLookupScope(
            workload_workspace="default",
            workload_kind=None,
            workload_instance_id=deployment_key("default", "srv"),
        ),
    )
    assert order[:3] == ["revoke", "cleanup-volumes", "register"]


@pytest.mark.asyncio
async def test_write_workload_identity_subject_token_labels_token_writer_container(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    token_writer = MagicMock()
    token_writer.wait.return_value = {"StatusCode": 0}
    mock_docker_client.containers.create.return_value = token_writer

    await docker_backend._write_workload_identity_subject_token(
        "wi-volume",
        "subject-token",
        workspace="default",
        deployment_name="srv",
    )

    create_kwargs = mock_docker_client.containers.create.call_args.kwargs
    assert create_kwargs["image"] == DEFAULT_WORKLOAD_TOKEN_WRITER_IMAGE
    assert create_kwargs["labels"][MANAGED_BY_KEY] == MANAGED_BY_LABEL
    assert create_kwargs["labels"][DEPLOYMENT_WORKSPACE_LABEL] == "default"
    assert create_kwargs["labels"][DEPLOYMENT_NAME_LABEL] == "srv"
    assert create_kwargs["labels"][RESOURCE_SCOPE_LABEL] == DEFAULT_RESOURCE_SCOPE
    token_writer.put_archive.assert_called_once()
    token_writer.start.assert_called_once()
    token_writer.wait.assert_called_once_with(timeout=60)
    token_writer.remove.assert_called_once_with(force=True)


@pytest.mark.asyncio
async def test_workload_identity_volume_label_mismatch_recreates_volume(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    existing = MagicMock()
    existing.attrs = {"Labels": {MANAGED_BY_KEY: MANAGED_BY_LABEL, DEPLOYMENT_NAME_LABEL: "other"}}
    mock_docker_client.volumes.get.return_value = existing
    labels = {
        MANAGED_BY_KEY: MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }

    await docker_backend._ensure_workload_identity_volume(volume_name="wi-volume", labels=labels)

    existing.remove.assert_called_once_with(force=True)
    mock_docker_client.volumes.create.assert_called_once_with(name="wi-volume", labels=labels)


@pytest.mark.asyncio
async def test_delete_deployment_revokes_workload_identity_delegations_and_volumes(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    config = _workload_identity_config()
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store
    mock_entities.get.side_effect = [
        Deployment(name="srv", workspace="default", deployment_config="cfg1"),
        config,
    ]
    mock_docker_client.containers.list.return_value = []
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    volume = MagicMock()
    volume.name = "wi-volume"
    volume.attrs = {
        "Labels": {
            MANAGED_BY_KEY: MANAGED_BY_LABEL,
            DEPLOYMENT_WORKSPACE_LABEL: "default",
            DEPLOYMENT_NAME_LABEL: "srv",
            RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
        }
    }
    mock_docker_client.volumes.list.return_value = [volume]

    update = await docker_backend.delete_deployment("default", "srv")

    assert update.status == "SUCCEEDED"
    workload_store.revoke_by_workload.assert_awaited_once_with(
        WorkloadDelegationLookupScope(
            workload_workspace="default",
            workload_kind=None,
            workload_instance_id=deployment_key("default", "srv"),
        )
    )
    volume.remove.assert_called_once_with(force=True)


@pytest.mark.asyncio
async def test_delete_deployment_revokes_default_workload_identity_when_config_missing(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store
    mock_entities.get.side_effect = NemoEntityNotFoundError("missing")
    mock_docker_client.containers.list.return_value = []
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.volumes.list.return_value = []

    update = await docker_backend.delete_deployment("default", "srv")

    assert update.status == "SUCCEEDED"
    workload_store.revoke_by_workload.assert_awaited_once_with(
        WorkloadDelegationLookupScope(
            workload_workspace="default",
            workload_kind=None,
            workload_instance_id=deployment_key("default", "srv"),
        )
    )


@pytest.mark.asyncio
async def test_revoke_workload_identity_delegations_uses_broad_scope(
    docker_backend: DockerDeploymentBackend,
) -> None:
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store

    await docker_backend._revoke_workload_delegations_for_deployment(workspace="default", name="srv")

    workload_store.revoke_by_workload.assert_awaited_once_with(
        WorkloadDelegationLookupScope(
            workload_workspace="default",
            workload_kind=None,
            workload_instance_id=deployment_key("default", "srv"),
        )
    )


@pytest.mark.asyncio
async def test_cleanup_missing_workload_identity_uses_broad_scope(
    docker_backend: DockerDeploymentBackend,
) -> None:
    workload_store = _workload_store()
    docker_backend._workload_delegations = workload_store

    await docker_backend._cleanup_missing_workload_identity(workspace="default", name="srv")

    workload_store.revoke_by_workload.assert_awaited_once_with(
        WorkloadDelegationLookupScope(
            workload_workspace="default",
            workload_kind=None,
            workload_instance_id=deployment_key("default", "srv"),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "old-deployment",
        "wrong-container",
        "partial",
        "unmounted",
        "distant-expiry",
        "audience",
        "exited",
        "missing",
    ],
)
async def test_refresh_workload_identity_uses_live_container_grant(
    caplog: pytest.LogCaptureFixture,
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    failure: str | None,
) -> None:
    config = _workload_identity_config()
    primary = _identity_container(docker_backend)
    if failure == "exited":
        stopped = _identity_container(docker_backend)
        stopped.status = "exited"
        mock_docker_client.containers.list.return_value = [stopped]
    elif failure == "missing":
        replacement = _identity_container(docker_backend)
        replacement.id = "replacement-container"
        mock_docker_client.containers.list.return_value = [replacement]
    else:
        mock_docker_client.containers.list.return_value = [primary]
    if failure == "unmounted":
        primary.attrs["Mounts"] = []
    delegation = _docker_workload_delegation(expires_in_seconds=1000 if failure == "distant-expiry" else 60)
    delegation.deployment_id = "old" if failure == "old-deployment" else "current-deployment-id"
    delegation.docker_container_id = "other" if failure == "wrong-container" else primary.id
    if failure == "audience":
        delegation.workload_audience = "old-audience"
    if failure == "partial":
        delegation.docker_container_id = None
    stale_grant = delegation.model_copy(update={"auth_context": AuthContext(principal_id="user:previous")})
    stale_grant.deployment_id = "previous"
    stale_grant._id = "stale-grant"
    store = _workload_store()
    store.list_by_workload.return_value = [stale_grant, delegation]
    docker_backend._workload_delegations = store
    mock_entities.get.return_value = _saved_deployment()
    writer = AsyncMock()

    mock_docker_client.containers.get.return_value = primary
    with (
        patch.object(docker_backend, "_write_workload_identity_subject_token", writer),
        patch.object(docker_backend, "_load_config_from_labels", AsyncMock(return_value=config)),
        patch("nemo_deployments_plugin.backends.docker.backend.check_readiness_probe", return_value=(False, "waiting")),
    ):
        await docker_backend.read_status(workspace="default", name="srv")

    assert mock_docker_client.containers.list.call_args.kwargs["ignore_removed"] is True
    store.adopt_docker_deployment.assert_not_awaited()
    if failure == "audience":
        assert "audience changed for default/srv (server), recreate the deployment" in caplog.text
    if failure is not None:
        store.renew.assert_not_awaited()
        writer.assert_not_awaited()
        return

    store.renew.assert_awaited_once()
    assert store.renew.await_args.args == (delegation.id,)
    assert store.renew.await_args.kwargs["expires_at"] > delegation.expires_at
    writer.assert_awaited_once()
    assert writer.await_args is not None
    volume, written_token = writer.await_args.args
    assert volume == primary.labels[DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL]
    proof = parse_opaque_docker_proof_token(written_token)
    assert proof.delegation_name == delegation.name
    assert verify_opaque_docker_proof_token_hash(
        proof.secret, store.renew.await_args.kwargs["opaque_subject_token_hash"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "wrong-creator",
        "invalid-proof",
        "previous-deployment",
        "wrong-role",
        "already-bound",
        "audience",
        "timeout",
    ],
)
async def test_refresh_legacy_workload_identity_requires_its_mounted_proof_and_creator(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    failure: str | None,
) -> None:
    primary = _identity_container(docker_backend, legacy=True)
    delegation = _docker_workload_delegation(expires_in_seconds=60)
    raw, proof_hash = create_opaque_docker_proof_token(delegation.name)
    delegation.opaque_subject_token_hash = proof_hash
    if failure == "audience":
        delegation.workload_audience = "old-audience"
    if failure == "previous-deployment":
        delegation._created_at = datetime.now(timezone.utc) - timedelta(days=1)
    if failure == "wrong-role":
        delegation.workload_generation = "sidecar"
    if failure == "already-bound":
        delegation.docker_container_id = "previous-container"
    if failure == "wrong-creator":
        delegation.auth_context = AuthContext(principal_id="user:previous")
    if failure == "invalid-proof":
        raw, _ = create_opaque_docker_proof_token(delegation.name)
    archive = build_token_archive(raw, name="token")
    mock_docker_client.containers.list.return_value = [primary]
    response = mock_docker_client.api.get.return_value
    response.__enter__.return_value = response
    response.raw.read1.side_effect = [archive.getvalue(), b""]
    if failure == "timeout":
        response.raw.read1.side_effect = ReadTimeoutError(
            HTTPConnectionPool("localhost"), None, "Docker archive stalled"
        )
    store = _workload_store()
    store.list_by_workload.return_value = [delegation]
    docker_backend._workload_delegations = store
    mock_entities.get.return_value = _saved_deployment()
    writer = AsyncMock()
    with patch.object(docker_backend, "_write_workload_identity_subject_token", writer):
        await docker_backend._refresh_workload_delegations_for_config(
            workspace="default", name="srv", config=_workload_identity_config()
        )
    if failure == "timeout":
        assert mock_docker_client.api.get.call_args.kwargs["timeout"] == 5
        response.__exit__.assert_called_once()
    if failure is None:
        store.adopt_docker_deployment.assert_awaited_once_with(
            delegation, deployment_id="current-deployment-id", container_id=primary.id
        )
        assert store.renew.await_args.args == (delegation.id,)
        writer.assert_awaited_once()
        bound = delegation.model_copy(
            update={"deployment_id": "current-deployment-id", "docker_container_id": primary.id}
        )
        store.list_by_workload.return_value = [bound]
        with patch.object(docker_backend, "_write_workload_identity_subject_token", writer):
            await docker_backend._refresh_workload_delegations_for_config(
                workspace="default", name="srv", config=_workload_identity_config()
            )
        mock_docker_client.api.get.assert_called_once()
        store.adopt_docker_deployment.assert_awaited_once()
        assert store.renew.await_count == 2
    else:
        store.adopt_docker_deployment.assert_not_awaited()
        store.renew.assert_not_awaited()
        writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_renewal_recovers_after_proof_write_and_failed_store_update(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    primary = _identity_container(docker_backend, legacy=True)
    grant = _docker_workload_delegation(expires_in_seconds=60)
    raw, original_hash = create_opaque_docker_proof_token(grant.name)
    grant.opaque_subject_token_hash = original_hash
    archive = build_token_archive(raw, name="token")
    mock_docker_client.containers.list.return_value = [primary]
    response = mock_docker_client.api.get.return_value
    response.__enter__.return_value = response
    response.raw.read1.side_effect = [archive.getvalue(), b""]
    mock_entities.get.return_value = _saved_deployment()
    page = MagicMock(data=[grant], pagination=MagicMock(page=1, total_pages=1))
    mock_entities.list.return_value = page
    docker_backend._workload_delegations = WorkloadDelegationStore(mock_entities)
    writer = AsyncMock()
    writes_at_failure = []

    def persist(entity: WorkloadDelegationEntity) -> WorkloadDelegationEntity:
        if entity.opaque_subject_token_hash != original_hash and not writes_at_failure:
            writes_at_failure.append(writer.await_count)
            raise TimeoutError("grant update timed out")
        saved = entity.model_copy()
        saved._db_version += 1
        page.data = [saved]
        mock_entities.get_by_id.return_value = saved
        return saved

    mock_entities.update.side_effect = persist
    config = _workload_identity_config()
    with patch.object(docker_backend, "_write_workload_identity_subject_token", writer):
        await docker_backend._refresh_workload_delegations_for_config(workspace="default", name="srv", config=config)
        assert writes_at_failure == [1]
        bound = page.data[0]
        assert bound.deployment_id == "current-deployment-id"
        assert bound.docker_container_id == primary.id
        assert bound.opaque_subject_token_hash == original_hash
        first = parse_opaque_docker_proof_token(writer.await_args_list[0].args[1])
        assert not verify_opaque_docker_proof_token_hash(first.secret, original_hash)

        await docker_backend._refresh_workload_delegations_for_config(workspace="default", name="srv", config=config)

    mock_docker_client.api.get.assert_called_once()
    assert mock_entities.update.await_count == 3
    assert writer.await_count == 2
    volume, token = writer.await_args_list[1].args
    assert volume == primary.labels[DOCKER_WORKLOAD_IDENTITY_VOLUME_LABEL]
    renewed = page.data[0]
    assert renewed.id == grant.id and renewed.expires_at > grant.expires_at
    proof = parse_opaque_docker_proof_token(token)
    assert proof.delegation_name == grant.name
    assert verify_opaque_docker_proof_token_hash(proof.secret, renewed.opaque_subject_token_hash)


@pytest.mark.asyncio
async def test_create_deployment_uses_executor_default_network(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {"docker_timeout": 60, "pull_images": False, "network": "nhx-e2e-test-network"},
        )
        backend._client = mock_docker_client

    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    update = await backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    _, create_kwargs = mock_docker_client.containers.create.call_args
    assert create_kwargs["network"] == "nhx-e2e-test-network"


@pytest.mark.asyncio
async def test_create_deployment_backend_config_network_overrides_executor_default(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {
                "docker_timeout": 60,
                "pull_images": False,
                "network": "executor-network",
                "allowed_networks": ["deployment-network"],
            },
        )
        backend._client = mock_docker_client

    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    update = await backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={"docker": {"network": "deployment-network"}},
    )

    assert update.status == "STARTING"
    _, create_kwargs = mock_docker_client.containers.create.call_args
    assert create_kwargs["network"] == "deployment-network"


@pytest.mark.asyncio
async def test_create_deployment_network_endpoint_mode_reports_container_url(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    free_host_ports: None,
) -> None:
    del free_host_ports
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {
                "docker_timeout": 60,
                "pull_images": False,
                "network": "nhx-e2e-test-network",
                "endpoint_mode": "network",
            },
        )
        backend._client = mock_docker_client

    mock_entities.get.return_value = published_port_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    update = await backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    assert len(update.endpoints) == 1
    assert update.endpoints[0].url == f"http://{container_name('default', 'srv')}:8000"


@pytest.mark.asyncio
async def test_create_deployment_maps_command_to_entrypoint(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """A spec's ``command`` overrides the image ENTRYPOINT; ``args`` is the CMD.

    This mirrors Kubernetes semantics and is required so a driven container
    (e.g. a packaged agent that bakes its own ``ENTRYPOINT``) runs the
    platform-supplied command instead of the image default.
    """
    mock_entities.get.return_value = sample_config()  # command=["echo"], args=["hello"]
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    _, create_kwargs = mock_docker_client.containers.create.call_args
    assert create_kwargs["entrypoint"] == ["echo"]
    assert create_kwargs["command"] == ["hello"]


def _delivered_files(put_archive: MagicMock) -> dict[str, bytes]:
    """Return {path: content} for the regular files in a ``put_archive`` payload."""
    (dest, archive), _ = put_archive.call_args
    assert dest == "/", "paths in the tar are absolute-rooted, so the target must be /"
    delivered: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            payload = tar.extractfile(member)
            assert payload is not None, f"regular file {member.name} has no payload"
            delivered[f"/{member.name}"] = payload.read()
    return delivered


@pytest.mark.asyncio
@pytest.mark.parametrize("sidecar_count", [0, 1, 2])
async def test_create_deployment_delivers_config_files_before_start(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    sidecar_count: int,
) -> None:
    """``config_files`` land in the container's filesystem before it starts.

    The server command reads its config at startup, so delivery after ``start``
    would race the process. Asserting the ordering is the point: dropping the
    delivery entirely used to be silent, and delivering it late
    fails the same way.
    """
    config = config_files_config()
    config = config.model_copy(
        update={
            "containers": [
                *config.containers,
                *(
                    config.containers[0].model_copy(update={"name": f"sidecar-{index}"})
                    for index in range(sidecar_count)
                ),
            ]
        }
    )
    mock_entities.get.return_value = config
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    containers = [MagicMock(id=f"container-{index}") for index in range(sidecar_count + 1)]
    mock_docker_client.containers.create.side_effect = containers

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    assert mock_docker_client.containers.create.call_count == len(containers)
    for created in containers:
        assert _delivered_files(created.put_archive) == {"/tmp/nemo/config.yaml": b"workflow:\n  _type: react_agent\n"}
        method_order = [name for name, _, _ in created.mock_calls]
        assert method_order.index("put_archive") < method_order.index("start")


@pytest.mark.asyncio
async def test_config_files_tar_carries_parent_dirs_and_mode(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """Nested paths bring their parent directories; files keep their declared mode.

    ``put_archive`` does not create missing parents, so a tar carrying only the
    leaf fails for any path below the image's existing tree.
    """
    mock_entities.get.return_value = config_files_config(path="/tmp/nemo/sub/agent.yaml", mode=0o600)
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    created = MagicMock(id="abc123")
    mock_docker_client.containers.create.return_value = created

    await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    (_, archive), _ = created.put_archive.call_args
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
        dirs = {m.name: m.mode for m in tar.getmembers() if m.isdir()}
        files = {m.name: m.mode for m in tar.getmembers() if m.isfile()}

    assert dirs == {"tmp": 0o1777, "tmp/nemo": 0o777, "tmp/nemo/sub": 0o755}
    assert files == {"tmp/nemo/sub/agent.yaml": 0o600}


@pytest.mark.asyncio
async def test_create_deployment_without_config_files_skips_put_archive(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    created = MagicMock(id="abc123")
    mock_docker_client.containers.create.return_value = created

    await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    created.put_archive.assert_not_called()
    created.start.assert_called_once()


@pytest.mark.asyncio
async def test_failed_config_delivery_removes_container_and_reports_error(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """A delivery failure must not leave a started container or a healthy status.

    Without this the container would run with no config and report STARTING,
    which is the silent-failure shape the original bug had.
    """
    mock_entities.get.return_value = config_files_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    created = MagicMock(id="abc123")
    created.put_archive.side_effect = APIError("no such container")
    mock_docker_client.containers.create.return_value = created

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    created.start.assert_not_called()
    created.remove.assert_called_once_with(force=True)
    assert update.status == "FAILED"


def _port_conflict_error(port: int) -> APIError:
    return APIError(
        f"driver failed programming external connectivity: Bind for 0.0.0.0:{port} failed: {_PORT_CONFLICT_MARKER}"
    )


@pytest.fixture
def free_host_ports(monkeypatch: pytest.MonkeyPatch, mock_docker_client: MagicMock) -> None:
    """Make host port allocation deterministic: nothing published, every probe free."""
    mock_docker_client.containers.list.return_value = []
    monkeypatch.setattr(ports_mod, "is_port_free", lambda port: True)


def _published_host_ports(run_mock: MagicMock) -> list[int]:
    return [kwargs["ports"]["8000/tcp"] for _, kwargs in run_mock.call_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("host_bind_error", [False, True], ids=["port-allocated", "host-bind-address-in-use"])
async def test_create_deployment_reallocates_port_after_docker_conflict(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    free_host_ports: None,
    host_bind_error: bool,
) -> None:
    """Docker's port reservations are invisible to the probe, so a publish can still lose a race."""
    first_port = docker_backend._executor_config.port_range_start
    server_container = MagicMock(id="abc123")
    mock_entities.get.return_value = published_port_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = server_container
    conflict = (
        APIError(
            "failed to set up container networking: driver failed programming external connectivity on endpoint srv: "
            f"failed to bind host port 0.0.0.0:{first_port}/tcp: address already in use"
        )
        if host_bind_error
        else _port_conflict_error(first_port)
    )
    server_container.start.side_effect = [conflict, None]

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    assert _published_host_ports(mock_docker_client.containers.create) == [first_port, first_port + 1]
    server_container.remove.assert_called_once_with(force=True)


@pytest.mark.asyncio
async def test_failed_server_removal_preserves_start_error_and_releases_gpu(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    pool = MagicMock()
    pool.allocate_gpu.return_value = [0]
    docker_backend._gpu_pool = pool
    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    created = MagicMock(id="failed-container")
    created.start.side_effect = DockerException("start failed")
    created.remove.side_effect = DockerException("removal timed out")
    mock_docker_client.containers.create.return_value = created

    with patch("nemo_deployments_plugin.backends.docker.backend.gpu_count_from_container", return_value=1):
        update = await docker_backend.create_deployment(
            workspace="default",
            name="srv",
            config_name="cfg1",
            labels={},
            backend_config={},
        )

    assert update.status == "FAILED"
    assert "start failed" in update.status_message
    created.remove.assert_called_once_with(force=True)
    pool.release_gpu.assert_called_once_with(deployment_key("default", "srv"))


@pytest.mark.asyncio
async def test_create_deployment_fails_after_repeated_port_conflicts(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    free_host_ports: None,
) -> None:
    first_port = docker_backend._executor_config.port_range_start
    server_container = MagicMock(id="abc123")
    mock_entities.get.return_value = published_port_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = server_container
    server_container.start.side_effect = [
        _port_conflict_error(first_port + offset) for offset in range(_PORT_CONFLICT_ATTEMPTS)
    ]

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "FAILED"
    assert _PORT_CONFLICT_MARKER in (update.status_message or "")
    published = _published_host_ports(mock_docker_client.containers.create)
    assert published == [first_port + offset for offset in range(_PORT_CONFLICT_ATTEMPTS)]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_message", ["no such image", "listen tcp :8000: bind: address already in use"])
async def test_create_deployment_does_not_retry_unrelated_start_failure(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    free_host_ports: None,
    error_message: str,
) -> None:
    server_container = MagicMock(id="abc123")
    mock_entities.get.return_value = published_port_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = server_container
    server_container.start.side_effect = APIError(error_message)

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "FAILED"
    mock_docker_client.containers.create.assert_called_once()


@pytest.mark.asyncio
async def test_create_lora_group_runs_init_server_and_sidecar(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """A LoRA-shaped config runs init-to-completion, then server, then sidecar.

    The sidecar shares the server's network namespace (network=container:<server>)
    and publishes no host ports; only the server maps ports.
    """
    mock_entities.get.return_value = lora_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")

    init_container = MagicMock()
    init_container.wait.return_value = {"StatusCode": 0}
    server_container = MagicMock(id="server123")
    sidecar_container = MagicMock(id="sidecar123")
    mock_docker_client.containers.create.side_effect = [init_container, server_container, sidecar_container]

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    calls = mock_docker_client.containers.create.call_args_list
    assert len(calls) == 3

    init_container.start.assert_called_once()
    init_container.wait.assert_called_once()
    init_container.remove.assert_called_once()

    server_kwargs = calls[1].kwargs
    assert server_kwargs["name"] == container_name("default", "srv")
    assert server_kwargs["labels"][CONTAINER_ROLE_LABEL] == "server"
    assert "ports" in server_kwargs
    assert server_kwargs.get("network", "") == ""

    sidecar_kwargs = calls[2].kwargs
    assert sidecar_kwargs["name"] == companion_container_name("default", "srv", "lora-adapters")
    assert sidecar_kwargs["labels"][CONTAINER_ROLE_LABEL] == "lora-adapters"
    assert sidecar_kwargs["network"] == f"container:{container_name('default', 'srv')}"
    assert "ports" not in sidecar_kwargs


@pytest.mark.asyncio
async def test_create_lora_group_fails_when_init_nonzero(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """A non-zero init container fails the deployment before the server starts."""
    mock_entities.get.return_value = lora_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")

    init_container = MagicMock()
    init_container.wait.return_value = {"StatusCode": 1}
    mock_docker_client.containers.create.return_value = init_container

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "FAILED"
    assert "init" in update.status_message.lower()
    assert mock_docker_client.containers.create.call_count == 1


@pytest.mark.asyncio
async def test_create_uses_a_local_image_without_pulling(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """An image the daemon already has, such as a locally built ``nhx-api:local``, is used as is."""
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(mock_client, {"docker_timeout": 60, "pull_images": True})
        backend._client = mock_docker_client

    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.images.get.return_value = MagicMock()  # present locally
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    update = await backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    mock_docker_client.images.pull.assert_not_called()
    mock_docker_client.containers.create.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pull_error",
    [APIError("404 not found"), DockerException("connection aborted")],
    ids=["registry-error", "transport-error"],
)
async def test_create_fails_and_frees_gpus_when_a_missing_image_cannot_be_pulled(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    pull_error: Exception,
) -> None:
    """A missing image that cannot be pulled fails the create and returns its GPUs to the pool."""
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(mock_client, {"docker_timeout": 60, "pull_images": True})
        backend._client = mock_docker_client
    gpu_pool = MagicMock()
    gpu_pool.allocate_gpu.return_value = [0]
    backend._gpu_pool = gpu_pool

    mock_entities.get.return_value = sample_config()
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.images.get.side_effect = NotFound("missing locally")
    mock_docker_client.images.pull.side_effect = pull_error

    with patch("nemo_deployments_plugin.backends.docker.backend.gpu_count_from_container", return_value=1):
        update = await backend.create_deployment(
            workspace="default",
            name="srv",
            config_name="cfg1",
            labels={"managed-by": MANAGED_BY_LABEL},
            backend_config={},
        )

    assert update.status == "FAILED"
    assert "pull image" in update.status_message.lower()
    gpu_pool.release_gpu.assert_called_once_with(deployment_key("default", "srv"))
    mock_docker_client.containers.create.assert_not_called()


@pytest.mark.asyncio
async def test_delete_removes_whole_group(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    """delete_deployment stops+removes every container in the group."""
    server = MagicMock()
    server.name = container_name("default", "srv")
    server.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    sidecar = MagicMock()
    sidecar.name = companion_container_name("default", "srv", "lora-adapters")
    sidecar.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    mock_docker_client.containers.list.return_value = [server, sidecar]

    update = await docker_backend.delete_deployment("default", "srv")

    assert update.status == "SUCCEEDED"
    server.remove.assert_called_once()
    sidecar.remove.assert_called_once()


@pytest.mark.asyncio
async def test_delete_scoped_deployment_does_not_remove_foreign_primary(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {"docker_timeout": 60, "pull_images": False, "resource_scope": "e2e-abc123"},
        )

    foreign = MagicMock()
    foreign.name = container_name("default", "srv")
    foreign.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: "other-scope",
    }
    mock_docker_client.containers.list.return_value = []
    mock_docker_client.containers.get.return_value = foreign

    update = await backend.delete_deployment("default", "srv")

    assert update.status == "SUCCEEDED"
    foreign.stop.assert_not_called()
    foreign.remove.assert_not_called()


@pytest.mark.asyncio
async def test_delete_default_scoped_deployment_does_not_remove_foreign_primary(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    scoped = MagicMock()
    scoped.name = container_name("default", "srv")
    scoped.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: "e2e-abc123",
    }
    mock_docker_client.containers.list.return_value = [scoped]
    mock_docker_client.containers.get.return_value = scoped

    update = await docker_backend.delete_deployment("default", "srv")

    assert update.status == "SUCCEEDED"
    scoped.stop.assert_not_called()
    scoped.remove.assert_not_called()


@pytest.mark.asyncio
async def test_create_lora_group_does_not_remove_foreign_stale_init_container(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {"docker_timeout": 60, "pull_images": False, "resource_scope": "e2e-abc123"},
        )

    foreign_stale = MagicMock()
    foreign_stale.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: "other-scope",
    }
    init_container = MagicMock()
    init_container.wait.return_value = {"StatusCode": 0}
    server_container = MagicMock(id="server123")
    sidecar_container = MagicMock(id="sidecar123")
    mock_entities.get.return_value = lora_config()
    mock_docker_client.containers.get.side_effect = [NotFound("missing"), foreign_stale]
    mock_docker_client.containers.create.side_effect = [init_container, server_container, sidecar_container]

    update = await backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    foreign_stale.remove.assert_not_called()


@pytest.mark.asyncio
async def test_create_volume_runs_init_chmod_container(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    """initChmod/initImage in the docker volume backend_config trigger an init
    chmod container so a non-root workload (the HF weight-puller) can write the
    otherwise root-owned named volume. This is the docker analogue of k8s fsGroup.
    """
    mock_docker_client.volumes.get.side_effect = NotFound("missing")
    mock_docker_client.volumes.create.return_value = MagicMock(name="vol")

    update = await docker_backend.create_volume(
        workspace="default",
        name="weights",
        size="40Gi",
        access_modes=["ReadWriteOnce"],
        backend_config={"docker": {"initChmod": "0777", "initImage": "docker.io/library/busybox"}},
    )

    assert update.status == "BOUND"
    labels = mock_docker_client.volumes.create.call_args.kwargs["labels"]
    assert labels[RESOURCE_SCOPE_LABEL] == DEFAULT_RESOURCE_SCOPE
    mock_docker_client.containers.run.assert_called_once()
    args, run_kwargs = mock_docker_client.containers.run.call_args
    assert args[0] == "docker.io/library/busybox"
    # chmod is invoked directly (no `sh -c`) so the mode is never shell-interpolated
    assert run_kwargs["entrypoint"] == ["chmod"]
    assert run_kwargs["command"] == ["0777", "/vol"]
    assert run_kwargs["remove"] is True
    # the init container must mount the volume it is fixing up
    assert any(b.get("bind") == "/vol" for b in run_kwargs["volumes"].values())


@pytest.mark.asyncio
async def test_create_volume_stays_pending_and_retries_when_init_chmod_fails(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    """FAILED is terminal and fails every deployment that mounts the volume, so a transient
    error (here the init image pull) leaves the volume PENDING; the next reconcile retries.
    """
    existing = MagicMock(name="vol")
    existing.attrs = {"Labels": volume_identity_labels("default", "weights", resource_scope=DEFAULT_RESOURCE_SCOPE)}
    mock_docker_client.volumes.get.side_effect = [NotFound("missing"), existing]
    mock_docker_client.containers.run.side_effect = [APIError("pull access denied for busybox"), None]
    backend_config = {"docker": {"initChmod": "0777", "initImage": "docker.io/library/busybox"}}

    first = await docker_backend.create_volume(
        workspace="default", name="weights", size="40Gi", access_modes=["ReadWriteOnce"], backend_config=backend_config
    )
    second = await docker_backend.create_volume(
        workspace="default", name="weights", size="40Gi", access_modes=["ReadWriteOnce"], backend_config=backend_config
    )

    assert first.status == "PENDING"
    assert "retrying" in first.status_message
    assert "pull access denied" in first.status_message
    assert second.status == "BOUND"
    mock_docker_client.volumes.create.assert_called_once()
    assert mock_docker_client.containers.run.call_count == 2


@pytest.mark.asyncio
async def test_create_volume_without_init_chmod_skips_container(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    mock_docker_client.volumes.get.side_effect = NotFound("missing")
    mock_docker_client.volumes.create.return_value = MagicMock(name="vol")

    update = await docker_backend.create_volume(
        workspace="default",
        name="weights",
        size="40Gi",
        access_modes=["ReadWriteOnce"],
        backend_config={},
    )

    assert update.status == "BOUND"
    mock_docker_client.containers.run.assert_not_called()


@pytest.mark.asyncio
async def test_create_volume_reruns_init_chmod_when_volume_already_exists(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    """A PENDING volume that already exists may be left over from a controller that stopped
    before the chmod finished, so the idempotent init container runs again without recreating it.
    """
    existing = MagicMock(name="vol")  # already exists, created by this platform scope
    existing.attrs = {"Labels": volume_identity_labels("default", "weights", resource_scope=DEFAULT_RESOURCE_SCOPE)}
    mock_docker_client.volumes.get.return_value = existing

    update = await docker_backend.create_volume(
        workspace="default",
        name="weights",
        size="40Gi",
        access_modes=["ReadWriteOnce"],
        backend_config={"docker": {"initChmod": "0777", "initImage": "docker.io/library/busybox"}},
    )

    assert update.status == "BOUND"
    mock_docker_client.volumes.create.assert_not_called()
    mock_docker_client.containers.run.assert_called_once()
    assert mock_docker_client.containers.run.call_args.kwargs["command"] == ["0777", "/vol"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "existing_labels",
    [
        pytest.param({}, id="unlabeled"),
        pytest.param(
            volume_identity_labels("default", "weights", resource_scope="other-instance"),
            id="other-resource-scope",
        ),
    ],
)
async def test_create_volume_refuses_init_chmod_on_volume_owned_by_another_scope(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
    existing_labels: dict[str, str],
) -> None:
    """The Docker volume name does not include the resource scope, so another platform instance
    on the same daemon can own a volume with this name. It must not be chmod'ed or adopted.
    """
    existing = MagicMock(name="vol")
    existing.attrs = {"Labels": existing_labels}
    mock_docker_client.volumes.get.return_value = existing

    update = await docker_backend.create_volume(
        workspace="default",
        name="weights",
        size="40Gi",
        access_modes=["ReadWriteOnce"],
        backend_config={"docker": {"initChmod": "0777", "initImage": "docker.io/library/busybox"}},
    )

    assert update.status == "FAILED"
    assert "not owned by this platform scope" in update.status_message
    assert RESOURCE_SCOPE_LABEL in update.status_message
    mock_docker_client.volumes.create.assert_not_called()
    mock_docker_client.containers.run.assert_not_called()


@pytest.mark.asyncio
async def test_read_status_ready_when_running_without_probe(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    container = MagicMock()
    container.id = "abc123def456"
    container.status = "running"
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESTART_POLICY_LABEL: "Always",
        CONFIG_NAME_LABEL: "cfg1",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    container.ports = {}
    container.attrs = container_attrs()
    mock_docker_client.containers.get.return_value = container
    mock_entities.get.return_value = sample_config()

    update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "READY"


def _running_container_with_published_port(host_port: int) -> MagicMock:
    container = MagicMock()
    container.id = "abc123def456"
    container.status = "running"
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESTART_POLICY_LABEL: "Always",
        CONFIG_NAME_LABEL: "cfg1",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    container.ports = {"8000/tcp": [{"HostPort": str(host_port)}]}
    container.attrs = container_attrs()
    return container


@pytest.mark.asyncio
async def test_read_status_ready_when_running_port_bound(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No declared probe, published port accepting connections -> READY.
    monkeypatch.setenv("NHX_LOOPBACK_ADDRESS", "127.0.0.1")
    mock_entities.get.return_value = sample_config()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        host_port = server.getsockname()[1]
        mock_docker_client.containers.get.return_value = _running_container_with_published_port(host_port)

        update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "READY"


@pytest.mark.asyncio
async def test_read_status_starting_when_running_port_not_bound(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No declared probe, nothing yet listening on the published port -> STARTING, so
    # READY does not race the workload's bind(). Hold the port bound-but-not-listening
    # for the whole probe so nothing else can bind and listen on it mid-test; a
    # connect() still gets ECONNREFUSED, the not-yet-bound state under test.
    monkeypatch.setenv("NHX_LOOPBACK_ADDRESS", "127.0.0.1")
    mock_entities.get.return_value = sample_config()
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        host_port = probe_socket.getsockname()[1]
        mock_docker_client.containers.get.return_value = _running_container_with_published_port(host_port)

        update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "STARTING"
    assert "not ready" in update.status_message


@pytest.mark.asyncio
async def test_read_status_network_endpoint_mode_probes_container_url(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {
                "docker_timeout": 60,
                "pull_images": False,
                "network": "nhx-e2e-test-network",
                "endpoint_mode": "network",
            },
        )
        backend._client = mock_docker_client

    mock_entities.get.return_value = published_port_config()
    mock_docker_client.containers.get.return_value = _running_container_with_published_port(49152)
    with patch(
        "nemo_deployments_plugin.backends.docker.backend.check_readiness_probe",
        new=AsyncMock(return_value=(True, "http probe 200")),
    ) as readiness:
        update = await backend.read_status(workspace="default", name="srv")

    target_url = f"http://{container_name('default', 'srv')}:8000"
    assert update.status == "READY"
    assert len(update.endpoints) == 1
    assert update.endpoints[0].url == target_url
    readiness.assert_awaited_once()
    await_args = readiness.await_args
    assert await_args is not None
    assert await_args.kwargs["host_url"] == target_url
    assert await_args.kwargs["host_ports"] == {8000: 8000}


@pytest.mark.asyncio
async def test_read_status_ready_when_running_udp_only_port(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    # A UDP-only workload has no TCP listener, so the default TCP probe is skipped and
    # running implies ready rather than wedging STARTING until the progress deadline.
    mock_entities.get.return_value = sample_config()
    container = _running_container_with_published_port(0)
    container.ports = {"9000/udp": [{"HostPort": "34567"}]}
    mock_docker_client.containers.get.return_value = container

    update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "READY"


def _running_server_container() -> MagicMock:
    container = MagicMock()
    container.id = "abc123def456"
    container.status = "running"
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESTART_POLICY_LABEL: "Always",
        CONFIG_NAME_LABEL: "cfg1",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    container.ports = {}
    container.attrs = container_attrs()
    return container


def _sidecar_container(role: str, status: str) -> MagicMock:
    sidecar = MagicMock()
    sidecar.status = status
    sidecar.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        CONTAINER_ROLE_LABEL: role,
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    return sidecar


@pytest.mark.asyncio
async def test_read_status_ready_when_sidecar_running(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """Server ready + adapters sidecar running => READY."""
    mock_docker_client.containers.get.return_value = _running_server_container()
    mock_entities.get.return_value = lora_config()  # server + lora-adapters sidecar
    mock_docker_client.containers.list.return_value = [_sidecar_container("lora-adapters", "running")]

    update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "READY"


@pytest.mark.asyncio
async def test_read_status_starting_when_sidecar_stopped(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """Server ready but the adapters sidecar is stopped => drop back to STARTING.

    Locks in the readiness gating: a present-but-not-running sidecar keeps the
    deployment out of READY.
    """
    mock_docker_client.containers.get.return_value = _running_server_container()
    mock_entities.get.return_value = lora_config()
    mock_docker_client.containers.list.return_value = [_sidecar_container("lora-adapters", "exited")]

    update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "STARTING"
    assert "sidecar" in update.status_message.lower()


@pytest.mark.asyncio
async def test_read_status_starting_when_sidecar_removed(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    """Server ready but the expected adapters sidecar is entirely gone => STARTING.

    A removed (not merely exited) sidecar is detected by comparing the expected
    sidecar roles from the config against the containers actually present.
    """
    mock_docker_client.containers.get.return_value = _running_server_container()
    mock_entities.get.return_value = lora_config()
    # The sidecar container has been removed: only unrelated containers remain.
    mock_docker_client.containers.list.return_value = []

    update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "STARTING"
    assert "sidecar" in update.status_message.lower()


@pytest.mark.asyncio
async def test_read_status_lost_when_missing_always(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_docker_client.containers.get.side_effect = NotFound("missing")

    deployment_entity = MagicMock()
    deployment_entity.deployment_config = "cfg1"

    async def get_side_effect(entity_type, name, workspace=None):
        if entity_type is Deployment:
            return deployment_entity
        return sample_config(restart_policy="Always")

    mock_entities.get.side_effect = get_side_effect
    gpu_pool = MagicMock()
    docker_backend._gpu_pool = gpu_pool

    update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "LOST"
    gpu_pool.release_gpu.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_policy", ["Never", "OnFailure"])
async def test_read_status_failed_and_releases_gpu_when_missing_one_shot(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    restart_policy: RestartPolicy,
) -> None:
    expected_container_name = container_name("default", "job")
    mock_docker_client.containers.get.side_effect = NotFound("missing")

    deployment_entity = MagicMock()
    deployment_entity.deployment_config = "cfg1"

    async def get_side_effect(entity_type, name, workspace=None):
        if entity_type is Deployment:
            return deployment_entity
        return sample_config(restart_policy=restart_policy)

    mock_entities.get.side_effect = get_side_effect
    gpu_pool = MagicMock()
    docker_backend._gpu_pool = gpu_pool

    update = await docker_backend.read_status(workspace="default", name="job")

    assert update.status == "FAILED"
    assert update.exit_code is None
    assert update.error_details == {
        "expected_container_name": expected_container_name,
    }
    gpu_pool.release_gpu.assert_called_once_with(deployment_key("default", "job"))


@pytest.mark.asyncio
async def test_read_status_observes_exited_never_container_without_removing(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
    mock_entities: AsyncMock,
) -> None:
    mock_entities.get.return_value = sample_config()
    container = MagicMock()
    container.id = "abc123def456"
    container.status = "exited"
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "job",
        RESTART_POLICY_LABEL: "Never",
        CONFIG_NAME_LABEL: "cfg1",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    container.ports = {}
    container.attrs = container_attrs(exit_code=0)
    mock_docker_client.containers.get.return_value = container

    update = await docker_backend.read_status(workspace="default", name="job")

    assert update.status == "SUCCEEDED"
    assert update.exit_code == 0
    container.remove.assert_not_called()


@pytest.mark.asyncio
async def test_read_status_retries_exited_on_failure_container_under_backoff_limit(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
    mock_entities: AsyncMock,
) -> None:
    mock_entities.get.return_value = sample_config()
    container = MagicMock()
    container.id = "abc123def456"
    container.status = "exited"
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "job",
        RESTART_POLICY_LABEL: "OnFailure",
        CONFIG_NAME_LABEL: "cfg1",
        BACKOFF_LIMIT_LABEL: "3",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    container.ports = {}
    container.attrs = container_attrs(exit_code=1, restart_count=2)
    mock_docker_client.containers.get.return_value = container
    gpu_pool = MagicMock()
    docker_backend._gpu_pool = gpu_pool

    update = await docker_backend.read_status(workspace="default", name="job")

    assert update.status == "STARTING"
    assert update.exit_code == 1
    assert "retry 2/3" in update.status_message
    gpu_pool.release_gpu.assert_not_called()


@pytest.mark.asyncio
async def test_read_status_fails_exited_on_failure_container_after_backoff_limit(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
    mock_entities: AsyncMock,
) -> None:
    mock_entities.get.return_value = sample_config()
    container = MagicMock()
    container.id = "abc123def456"
    container.status = "exited"
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "job",
        RESTART_POLICY_LABEL: "OnFailure",
        CONFIG_NAME_LABEL: "cfg1",
        BACKOFF_LIMIT_LABEL: "3",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    container.ports = {}
    container.attrs = container_attrs(exit_code=1, restart_count=3)
    mock_docker_client.containers.get.return_value = container
    gpu_pool = MagicMock()
    docker_backend._gpu_pool = gpu_pool

    update = await docker_backend.read_status(workspace="default", name="job")

    assert update.status == "FAILED"
    assert update.exit_code == 1
    gpu_pool.release_gpu.assert_called_once_with(deployment_key("default", "job"))


@pytest.mark.asyncio
async def test_read_status_treats_zero_on_failure_backoff_as_unlimited(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
    mock_entities: AsyncMock,
) -> None:
    mock_entities.get.return_value = sample_config()
    container = MagicMock()
    container.id = "abc123def456"
    container.status = "exited"
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "job",
        RESTART_POLICY_LABEL: "OnFailure",
        CONFIG_NAME_LABEL: "cfg1",
        BACKOFF_LIMIT_LABEL: "0",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    container.ports = {}
    container.attrs = container_attrs(exit_code=1, restart_count=7)
    mock_docker_client.containers.get.return_value = container
    gpu_pool = MagicMock()
    docker_backend._gpu_pool = gpu_pool

    update = await docker_backend.read_status(workspace="default", name="job")

    assert update.status == "STARTING"
    assert update.exit_code == 1
    assert "retry 7/unlimited" in update.status_message
    gpu_pool.release_gpu.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("restart_policy", "expected_status", "should_release_gpu"),
    [
        ("Always", "LOST", False),
        ("Never", "FAILED", True),
    ],
)
async def test_read_status_treats_foreign_container_as_missing(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
    restart_policy: RestartPolicy,
    expected_status: str,
    should_release_gpu: bool,
) -> None:
    gpu_pool = MagicMock()
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=gpu_pool),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {"docker_timeout": 60, "pull_images": False, "resource_scope": "e2e-abc123"},
        )

    foreign = MagicMock()
    foreign.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: "other-scope",
    }
    mock_docker_client.containers.get.return_value = foreign

    deployment_entity = MagicMock()
    deployment_entity.deployment_config = "cfg1"

    async def get_side_effect(entity_type, name, workspace=None):
        if entity_type is Deployment:
            return deployment_entity
        return sample_config(restart_policy=restart_policy)

    mock_entities.get.side_effect = get_side_effect

    update = await backend.read_status(workspace="default", name="srv")

    assert update.status == expected_status
    foreign.reload.assert_not_called()
    if should_release_gpu:
        gpu_pool.release_gpu.assert_called_once_with(deployment_key("default", "srv"))
    else:
        gpu_pool.release_gpu.assert_not_called()


@pytest.mark.asyncio
async def test_read_status_unknown_on_transient_docker_error(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    mock_docker_client.containers.get.side_effect = APIError("connection reset")

    update = await docker_backend.read_status(workspace="default", name="srv")

    assert update.status == "UNKNOWN"
    assert "Docker API error" in update.status_message


@pytest.mark.asyncio
async def test_delete_deployment_idempotent(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    mock_docker_client.containers.get.side_effect = NotFound("missing")

    update = await docker_backend.delete_deployment("default", "srv")

    assert update.status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_list_managed_deployment_names(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    container = MagicMock()
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    mock_docker_client.containers.list.return_value = [container]

    names = await docker_backend.list_managed_deployment_names()

    assert names == ["default/srv"]


def _one_shot_server_container(
    *,
    restart_policy: str,
    status: str = "exited",
    exit_code: int = 0,
    restart_count: int = 0,
    backoff_limit: str = "6",
) -> MagicMock:
    container = MagicMock()
    container.name = container_name("default", "job")
    container.wait.return_value = {"StatusCode": exit_code}
    container.labels = {
        RESTART_POLICY_LABEL: restart_policy,
        BACKOFF_LIMIT_LABEL: backoff_limit,
    }
    container.status = status
    container.attrs = {
        **container_attrs(exit_code=exit_code),
        "RestartCount": restart_count,
    }
    return container


@pytest.mark.asyncio
async def test_create_never_job_returns_succeeded_when_container_exits_immediately(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="Never")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = _one_shot_server_container(
        restart_policy="Never",
        exit_code=0,
    )

    update = await docker_backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "SUCCEEDED"
    assert update.exit_code == 0
    mock_docker_client.containers.create.return_value.wait.assert_called_once_with(timeout=5)


@pytest.mark.asyncio
async def test_create_never_job_uses_configured_oneshot_observe_timeout(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {"docker_timeout": 600, "oneshot_observe_timeout_seconds": 7, "pull_images": False},
        )
        backend._client = mock_docker_client

    mock_entities.get.return_value = sample_config(restart_policy="Never")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = _one_shot_server_container(
        restart_policy="Never",
        exit_code=0,
    )

    update = await backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "SUCCEEDED"
    mock_docker_client.containers.create.return_value.wait.assert_called_once_with(timeout=7)


@pytest.mark.asyncio
async def test_create_never_job_returns_failed_on_non_zero_exit(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="Never")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = _one_shot_server_container(
        restart_policy="Never",
        exit_code=42,
    )

    update = await docker_backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "FAILED"
    assert update.exit_code == 42


@pytest.mark.asyncio
async def test_create_on_failure_returns_succeeded_when_already_exited_zero(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="OnFailure")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    server = _one_shot_server_container(restart_policy="OnFailure", exit_code=0)
    mock_docker_client.containers.create.return_value = server

    update = await docker_backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "SUCCEEDED"
    assert update.exit_code == 0
    server.wait.assert_not_called()


@pytest.mark.asyncio
async def test_create_on_failure_returns_starting_when_failed_under_backoff(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="OnFailure")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    server = _one_shot_server_container(
        restart_policy="OnFailure",
        exit_code=1,
        restart_count=2,
        backoff_limit="6",
    )
    mock_docker_client.containers.create.return_value = server

    update = await docker_backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    assert update.exit_code == 1
    assert "retry 2/6" in update.status_message


@pytest.mark.asyncio
async def test_create_on_failure_returns_starting_when_still_running(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="OnFailure")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    server = _one_shot_server_container(restart_policy="OnFailure", status="running", exit_code=0)
    mock_docker_client.containers.create.return_value = server

    update = await docker_backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    assert "created" in update.status_message.lower()
    server.wait.assert_not_called()


@pytest.mark.asyncio
async def test_create_never_job_returns_starting_when_wait_times_out(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="Never")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    server = _one_shot_server_container(restart_policy="Never", exit_code=0)
    server.wait.side_effect = ReadTimeout("timed out")
    mock_docker_client.containers.create.return_value = server

    update = await docker_backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    assert "after observe wait (5s)" in update.status_message
    server.wait.assert_called_once_with(timeout=5)


@pytest.mark.asyncio
async def test_create_never_job_returns_starting_when_wait_connection_error(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="Never")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    server = _one_shot_server_container(restart_policy="Never", exit_code=0)
    server.wait.side_effect = RequestsConnectionError("connection reset")
    mock_docker_client.containers.create.return_value = server

    update = await docker_backend.create_deployment(
        workspace="default",
        name="job",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    assert "after observe wait (5s)" in update.status_message
    server.wait.assert_called_once_with(timeout=5)


@pytest.mark.asyncio
async def test_create_never_job_cleans_up_on_wait_error(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="Never")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    server = _one_shot_server_container(restart_policy="Never", exit_code=0)
    server.wait.side_effect = RuntimeError("boom")
    mock_docker_client.containers.create.return_value = server

    with patch.object(
        docker_backend,
        "delete_deployment",
        new_callable=AsyncMock,
        return_value=BackendStatusUpdate(status="SUCCEEDED", status_message="deleted"),
    ) as mock_delete:
        update = await docker_backend.create_deployment(
            workspace="default",
            name="job",
            config_name="cfg1",
            labels={"managed-by": MANAGED_BY_LABEL},
            backend_config={},
        )

    assert update.status == "FAILED"
    mock_delete.assert_awaited_once_with("default", "job")


@pytest.mark.asyncio
async def test_create_always_still_returns_starting(
    docker_backend: DockerDeploymentBackend,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    mock_entities.get.return_value = sample_config(restart_policy="Always")
    mock_docker_client.containers.get.side_effect = NotFound("missing")
    mock_docker_client.containers.create.return_value = MagicMock(id="abc123")

    update = await docker_backend.create_deployment(
        workspace="default",
        name="srv",
        config_name="cfg1",
        labels={"managed-by": MANAGED_BY_LABEL},
        backend_config={},
    )

    assert update.status == "STARTING"
    mock_docker_client.containers.create.return_value.wait.assert_not_called()


@pytest.mark.asyncio
async def test_default_list_managed_deployment_names_ignores_foreign_scoped_resources(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    default_scoped = MagicMock()
    default_scoped.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: DEFAULT_RESOURCE_SCOPE,
    }
    scoped = MagicMock()
    scoped.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "foreign",
        RESOURCE_SCOPE_LABEL: "e2e-abc123",
    }
    mock_docker_client.containers.list.return_value = [default_scoped, scoped]

    names = await docker_backend.list_managed_deployment_names()

    assert names == ["default/srv"]


@pytest.mark.asyncio
async def test_list_managed_deployment_names_scopes_docker_query(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {"docker_timeout": 60, "pull_images": False, "resource_scope": "e2e-abc123"},
        )

    container = MagicMock()
    container.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: "e2e-abc123",
    }
    mock_docker_client.containers.list.return_value = [container]

    names = await backend.list_managed_deployment_names()

    assert names == ["default/srv"]
    mock_docker_client.containers.list.assert_called_once_with(
        all=True,
        filters={
            "label": [
                f"{MANAGED_BY_KEY}={MANAGED_BY_LABEL}",
                f"{RESOURCE_SCOPE_LABEL}=e2e-abc123",
            ]
        },
    )


@pytest.mark.asyncio
async def test_get_logs_treats_foreign_container_as_missing(
    mock_client: MagicMock,
    mock_entities: AsyncMock,
    mock_docker_client: MagicMock,
) -> None:
    with (
        patch("nemo_deployments_plugin.backends.docker.backend.AsyncEntitiesClient"),
        patch("nemo_deployments_plugin.backends.docker.backend.NemoEntitiesClient", return_value=mock_entities),
        patch("nemo_deployments_plugin.backends.docker.backend.get_shared_gpu_pool", return_value=None),
        patch("nemo_deployments_plugin.backends.docker.backend.probe_docker", return_value=ProbeResult(available=True)),
        patch("nemo_deployments_plugin.backends.docker.backend._docker_from_env", return_value=mock_docker_client),
    ):
        backend = DockerDeploymentBackend(
            mock_client,
            {"docker_timeout": 60, "pull_images": False, "resource_scope": "e2e-abc123"},
        )

    foreign = MagicMock()
    foreign.labels = {
        "managed-by": MANAGED_BY_LABEL,
        DEPLOYMENT_WORKSPACE_LABEL: "default",
        DEPLOYMENT_NAME_LABEL: "srv",
        RESOURCE_SCOPE_LABEL: "other-scope",
    }
    mock_docker_client.containers.get.return_value = foreign

    logs = await backend.get_logs(workspace="default", name="srv")

    assert logs.lines == [f"Container {container_name('default', 'srv')} not found"]
    foreign.logs.assert_not_called()


@pytest.mark.asyncio
async def test_create_volume_bound(
    docker_backend: DockerDeploymentBackend,
    mock_docker_client: MagicMock,
) -> None:
    volume = MagicMock()
    volume.name = "dep-vol-default-data"
    mock_docker_client.volumes.get.side_effect = NotFound("missing")
    mock_docker_client.volumes.create.return_value = volume

    update = await docker_backend.create_volume(
        workspace="default",
        name="data",
        size="1Gi",
        access_modes=["ReadWriteOnce"],
        backend_config={},
    )

    assert update.status == "BOUND"


@pytest.mark.parametrize(
    ("shm_size", "expected"),
    [("32Gi", 32 * 2**30), ("8G", 8 * 10**9), ("1Ti", 2**40), ("512Mi", 512 * 2**20), (None, None)],
)
def test_build_run_kwargs_sizes_dev_shm(
    docker_backend: DockerDeploymentBackend, shm_size: str | None, expected: str | None
) -> None:
    config = sample_config().model_copy(update={"shm_size": shm_size})
    run_kwargs = docker_backend._build_run_kwargs(
        workspace="default",
        config=config,
        container=config.containers[0],
        name="srv",
        labels={},
        host_ports={},
        gpu_ids=[],
        network=None,
    )
    assert run_kwargs.get("shm_size") == expected


@pytest.mark.asyncio
async def test_cleanup_prepared_identity_revokes_exact_saved_grant(docker_backend: DockerDeploymentBackend) -> None:
    store = _workload_store()
    docker_backend._workload_delegations = store
    with patch.object(docker_backend, "_remove_workload_identity_volume", new_callable=AsyncMock) as remove:
        await docker_backend._cleanup_prepared_workload_identity(("old-volume", "old-grant"), reason="failed start")
    store.revoke_by_id.assert_awaited_once_with("old-grant")
    remove.assert_awaited_once_with("old-volume")


@pytest.mark.asyncio
async def test_audience_change_requires_recreation_before_proof_write(docker_backend: DockerDeploymentBackend) -> None:
    config = _workload_identity_config()
    delegation = _docker_workload_delegation(expires_in_seconds=60)
    old_hash = delegation.opaque_subject_token_hash
    old_expiry = delegation.expires_at
    store = _workload_store()
    docker_backend._workload_delegations = store
    with (
        patch(
            "nemo_deployments_plugin.backends.docker.backend.get_workload_delegation_audience",
            return_value="new-audience",
        ),
        patch.object(docker_backend, "_write_workload_identity_subject_token", new_callable=AsyncMock) as writer,
        pytest.raises(WorkloadDelegationValidationError, match="recreate the deployment"),
    ):
        await docker_backend._refresh_docker_workload_delegation(
            workspace="default",
            name="srv",
            volume_name="mounted-grant",
            config=config,
            delegation=delegation,
            now=datetime.now(timezone.utc),
        )
    writer.assert_not_awaited()
    store.renew.assert_not_awaited()
    assert delegation.workload_audience == "nemo-helix"
    assert delegation.opaque_subject_token_hash == old_hash
    assert delegation.expires_at == old_expiry
