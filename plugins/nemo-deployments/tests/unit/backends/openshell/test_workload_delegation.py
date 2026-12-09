# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenShell deployments under workload token exchange: grant, provider, sandbox binding, renewal and release."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from nemo_deployments_plugin.backends.labels import CONFIG_NAME_LABEL
from nemo_deployments_plugin.backends.openshell import backend as backend_module
from nemo_deployments_plugin.backends.openshell.backend import (
    WORKLOAD_DELEGATION_ID_LABEL,
    OpenShellDeploymentBackend,
    _sandbox_name,
)
from nemo_deployments_plugin.backends.openshell.config import HelixEgressConfig
from nemo_deployments_plugin.backends.workload_identity import workload_delegation_scope
from nemo_deployments_plugin.entities import (
    Container,
    ContainerPort,
    Deployment,
    DeploymentConfig,
    WorkloadIdentitySpec,
)
from nemo_deployments_plugin.types import DeploymentStatus
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.auth.workload_delegations import (
    WorkloadDelegationAlreadyActiveError,
    WorkloadDelegationConflictError,
    WorkloadDelegationEntity,
    WorkloadDelegationLookupScope,
    parse_opaque_docker_proof_token,
    verify_opaque_docker_proof_token_hash,
)
from nemo_helix_plugin.openshell.types import GatewayCredentialConfig, ProviderAccessRevoked
from openshell._proto import openshell_pb2 as pb

PROVIDER = "nhx-platform-access"
SANDBOX_ID = "sandbox-uuid-1"
CREATOR = AuthContext(principal_id="creator@example.com", principal_groups=["editors"])


class RpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode) -> None:
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return "gateway detail"


class Grants:
    """In-memory stand-in for the delegation store: one active grant per name, write-once binding."""

    def __init__(self) -> None:
        self.by_id: dict[str, WorkloadDelegationEntity] = {}
        self.deleted: list[str] = []
        self.renewed: list[str] = []
        self.fail_bind = False

    async def register(
        self, entity: WorkloadDelegationEntity, *, require_opaque_subject_token_hash: bool = False
    ) -> WorkloadDelegationEntity:
        assert require_opaque_subject_token_hash and entity.opaque_subject_token_hash
        if any(grant.name == entity.name for grant in self.by_id.values()):
            raise WorkloadDelegationAlreadyActiveError("active")
        saved = entity.model_copy()
        saved._id = f"grant-{len(self.by_id) + len(self.deleted) + 1}"
        saved._db_version = 1
        self.by_id[saved.id] = saved
        return saved

    async def bind_docker_container(self, delegation_id: str, container_id: str) -> WorkloadDelegationEntity:
        grant = self.by_id[delegation_id]
        if self.fail_bind or grant.docker_container_id not in (None, container_id):
            raise WorkloadDelegationConflictError("bound elsewhere")
        grant.docker_container_id = container_id
        return grant

    async def list_by_workload(self, scope: WorkloadDelegationLookupScope) -> list[WorkloadDelegationEntity]:
        return [
            grant
            for grant in self.by_id.values()
            if (grant.workload_workspace, grant.workload_id) == (scope.workload_workspace, scope.workload_instance_id)
            and scope.workload_kind in (None, grant.workload_kind)
        ]

    async def revoke_by_workload(self, scope: WorkloadDelegationLookupScope) -> None:
        for grant in await self.list_by_workload(scope):
            del self.by_id[grant.id]
            self.deleted.append(grant.id)

    async def renew(self, delegation_id: str, *, expected_db_version: int, expires_at: datetime, **rotation: str):
        assert not rotation, "The proof is never rotated"
        grant = self.by_id[delegation_id]
        assert grant.db_version == expected_db_version
        grant.expires_at = expires_at
        self.renewed.append(delegation_id)
        return grant


class Provisioner:
    def __init__(self) -> None:
        self.prepare_platform_access = AsyncMock(return_value=PROVIDER)
        self.renew_platform_access = AsyncMock()
        self.cleanup = AsyncMock()


def deployment_config(*, workload_identity: WorkloadIdentitySpec | None = None) -> DeploymentConfig:
    return DeploymentConfig(
        name="cfg1",
        workspace="default",
        workload_identity=workload_identity,
        containers=[
            Container(
                name="web",
                image="img:latest",
                command=["python3", "-m", "http.server"],
                args=["8000"],
                ports=[ContainerPort(containerPort=8000, name="http")],
            )
        ],
    )


@pytest.fixture
def config() -> DeploymentConfig:
    return deployment_config()


@pytest.fixture
def provisioner() -> Provisioner:
    return Provisioner()


@pytest.fixture
def backend(
    openshell_backend: OpenShellDeploymentBackend,
    mock_entities: AsyncMock,
    mock_stub: MagicMock,
    config: DeploymentConfig,
    provisioner: Provisioner,
) -> Iterator[OpenShellDeploymentBackend]:
    """A backend in workload token mode with an approved platform access profile."""
    openshell_backend._executor_config.platform_egress = HelixEgressConfig(host="platform", port=8080)
    openshell_backend._executor_config.gateway_credentials = GatewayCredentialConfig(
        gateway_id="gateway",
        registration_key_file=Path("/run/key"),
        credential_refresh_verified=True,
        renewal_mode="helix",
        platform_profile="helix-platform",
        profiles={"service-read": {"workspaces": ["default"], "credential_keys": ["API_TOKEN"]}},
    )
    openshell_backend._policy = openshell_backend._build_executor_policy()
    deployment = Deployment(name="srv", workspace="default", deployment_config="cfg1")
    deployment._id = "deployment-1"

    async def get(entity_type: type, name: str, **_: object) -> object:
        return deployment if entity_type is Deployment else config

    mock_entities.get.side_effect = get
    mock_stub.GetSandbox.side_effect = RpcError(grpc.StatusCode.NOT_FOUND)
    mock_stub.CreateSandbox.return_value = pb.SandboxResponse(sandbox={"metadata": {"id": SANDBOX_ID}})
    openshell_backend._workload_delegations = Grants()  # ty: ignore[invalid-assignment]

    @asynccontextmanager
    async def provider_provisioner() -> AsyncGenerator[Provisioner]:
        yield provisioner

    with (
        patch.object(openshell_backend, "_provider_provisioner", provider_provisioner),
        patch.object(backend_module, "platform_auth_enabled", return_value=True),
        patch.object(backend_module, "is_workload_identity_token_exchange_enabled", return_value=True),
        patch.object(backend_module, "get_platform_config", return_value=MagicMock(base_url="http://platform:8080")),
        patch(
            "nemo_deployments_plugin.backends.workload_identity.is_workload_identity_token_exchange_enabled",
            return_value=True,
        ),
    ):
        yield openshell_backend


def grants(backend: OpenShellDeploymentBackend) -> Grants:
    store = backend._workload_delegations
    assert isinstance(store, Grants)
    return store


async def create(backend: OpenShellDeploymentBackend, auth_context: AuthContext | None = CREATOR):
    return await backend.create_deployment(
        workspace="default", name="srv", config_name="cfg1", labels={}, backend_config={}, auth_context=auth_context
    )


async def test_create_registers_a_grant_and_keeps_the_proof_out_of_the_sandbox(backend, mock_stub, provisioner) -> None:
    update = await create(backend)

    assert update.status == "STARTING"
    (grant,) = grants(backend).by_id.values()
    scope = workload_delegation_scope(workspace="default", deployment_name="srv", config=deployment_config())
    assert (grant.workload_workspace, grant.workload_kind, grant.workload_id) == (
        "default",
        "deployment",
        scope.workload_instance_id,
    )
    assert grant.auth_context.principal_id == "creator@example.com"
    # The grant is bound to the ID the gateway minted, not to a name or label.
    assert grant.docker_container_id == SANDBOX_ID

    prepared = provisioner.prepare_platform_access.await_args.kwargs
    assert grant.opaque_subject_token_hash is not None
    assert verify_opaque_docker_proof_token_hash(
        parse_opaque_docker_proof_token(prepared["proof"]).secret, grant.opaque_subject_token_hash
    )
    assert prepared["workload"].id == "deployment-1"
    assert prepared["workload_id"] == _sandbox_name("default", "srv")
    request = mock_stub.CreateSandbox.call_args.args[0]
    assert prepared["proof"] not in str(request)
    assert request.labels[WORKLOAD_DELEGATION_ID_LABEL] == grant.id
    assert list(request.spec.providers) == [PROVIDER]
    bound = [
        (endpoint.host, endpoint.credential_binding.provider)
        for rule in request.spec.policy.network_policies.values()
        for endpoint in rule.endpoints
        if endpoint.credential_binding.provider
    ]
    assert bound == [("platform", PROVIDER)]


@pytest.mark.parametrize(
    "change", ["no-creator", "no-profile", "no-credentials", "no-egress", "tls-skip", "refresh-unverified"]
)
async def test_create_fails_closed_before_creating_anything(backend, mock_stub, provisioner, change: str) -> None:
    executor = backend._executor_config
    if change == "no-profile":
        executor.gateway_credentials.platform_profile = None
    elif change == "no-credentials":
        executor.gateway_credentials = None
    elif change == "no-egress":
        executor.platform_egress = None
    elif change == "tls-skip":
        executor.platform_egress = HelixEgressConfig(host="platform", port=8080, tls="skip")
    elif change == "refresh-unverified":
        executor.gateway_credentials.credential_refresh_verified = False

    update = await create(backend, None if change == "no-creator" else CREATOR)

    assert update.status == "FAILED"
    assert not grants(backend).by_id
    provisioner.prepare_platform_access.assert_not_awaited()
    mock_stub.CreateSandbox.assert_not_called()


async def test_a_grant_left_by_a_vanished_sandbox_is_deleted_before_a_new_proof_is_minted(backend) -> None:
    await create(backend)
    (stale,) = grants(backend).by_id.values()

    await create(backend)

    (fresh,) = grants(backend).by_id.values()
    assert grants(backend).deleted == [stale.id]
    assert fresh.opaque_subject_token_hash != stale.opaque_subject_token_hash


@pytest.mark.parametrize("failure", ["provider", "create-rpc", "bind"])
async def test_partial_provisioning_revokes_the_grant_and_its_provider(
    backend, mock_stub, provisioner, failure: str
) -> None:
    if failure == "provider":
        provisioner.prepare_platform_access.side_effect = RuntimeError("ticket=secret-proof")
    elif failure == "create-rpc":
        mock_stub.CreateSandbox.side_effect = RpcError(grpc.StatusCode.UNAVAILABLE)
    else:
        grants(backend).fail_bind = True

    update = await create(backend)

    assert "secret-proof" not in str(update)
    assert not grants(backend).by_id and grants(backend).deleted == ["grant-1"]
    if failure == "create-rpc":
        # The sandbox may exist remotely: the deployment keeps its cleanup intent.
        assert update.status == "DELETING"
        assert update.error_details == {"reason": "provider_cleanup_pending"}
    else:
        assert update.status == "FAILED"
        provisioner.cleanup.assert_awaited_once()
        mock_stub.DeleteSandbox.assert_called_once()


def ready_sandbox(*, labelled: bool = True) -> pb.SandboxResponse:
    labels = {CONFIG_NAME_LABEL: "cfg1", "nemo-helix/deployment-name": "srv"}
    if labelled:
        labels[WORKLOAD_DELEGATION_ID_LABEL] = "grant-1"
    return pb.SandboxResponse(
        sandbox={"metadata": {"id": SANDBOX_ID, "labels": labels}, "status": {"phase": pb.SANDBOX_PHASE_READY}}
    )


def launch_scripts(mock_stub: MagicMock) -> list[str]:
    return [call.args[0].command[-1] for call in mock_stub.ExecSandbox.call_args_list]


def exec_exit(code: int) -> list[MagicMock]:
    event = MagicMock()
    event.HasField.side_effect = lambda field: field == "exit"
    event.exit.exit_code = code
    return [event]


async def test_launch_sends_the_placeholder_as_bearer_and_no_identity(backend, mock_stub) -> None:
    await create(backend)
    mock_stub.GetSandbox.side_effect = None
    mock_stub.GetSandbox.return_value = ready_sandbox()
    # Marker probes report "not launched"; the launch itself succeeds.
    mock_stub.ExecSandbox.side_effect = lambda request, **_: exec_exit(
        0 if "openshell.launch" in request.command[-1] else 1
    )

    update = await backend.read_status(workspace="default", name="srv")

    assert update.status == "STARTING"
    (launch,) = [script for script in launch_scripts(mock_stub) if "openshell.launch" in script]
    assert "--bearer-env NHX_PLATFORM_ACCESS_TOKEN" in launch
    assert "--upstream http://platform:8080" in launch
    assert "--principal" not in launch and "--on-behalf-of" not in launch and "creator@example.com" not in launch


async def test_a_sandbox_without_a_grant_is_not_launched(backend, mock_stub) -> None:
    mock_stub.GetSandbox.side_effect = None
    mock_stub.GetSandbox.return_value = ready_sandbox(labelled=False)
    mock_stub.ExecSandbox.side_effect = lambda request, **_: exec_exit(1)

    update = await backend.read_status(workspace="default", name="srv")

    assert update.status == "FAILED"
    assert "no delegated Helix access" in update.status_message
    assert not [script for script in launch_scripts(mock_stub) if "openshell.launch" in script]
    mock_stub.DeleteSandbox.assert_called_once()


@pytest.mark.parametrize(
    ("config", "remaining", "renewed"),
    [
        (deployment_config(), 3000, False),
        (deployment_config(), 1700, True),
        (deployment_config(), -60, True),  # An expired grant of a live deployment is recovered.
        (
            deployment_config(
                workload_identity=WorkloadIdentitySpec(enabled=True, workloadId="srv", tokenExpirationSeconds=600)
            ),
            400,
            False,
        ),
        (
            deployment_config(
                workload_identity=WorkloadIdentitySpec(enabled=True, workloadId="srv", tokenExpirationSeconds=600)
            ),
            200,
            True,
        ),
    ],
)
async def test_status_reads_keep_a_live_grant_from_expiring(
    backend, provisioner, config, remaining: int, renewed: bool
) -> None:
    await create(backend)
    (grant,) = grants(backend).by_id.values()
    proof_hash = grant.opaque_subject_token_hash
    grant.expires_at = datetime.now(UTC) + timedelta(seconds=remaining)
    backend._read_sandbox_status = AsyncMock(return_value=backend_module.BackendStatusUpdate(status="READY"))

    update = await backend.read_status(workspace="default", name="srv")

    assert update.status == "READY" and not update.status_message
    assert (grants(backend).renewed == [grant.id]) == renewed
    assert grant.is_active() == (renewed or remaining > 0)
    assert grant.opaque_subject_token_hash == proof_hash
    renewal = provisioner.renew_platform_access.await_args.kwargs
    assert renewal["auth_context"].principal_id == "creator@example.com"
    assert renewal["workload"].id == "deployment-1"


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (ProviderAccessRevoked("gone"), "Platform access was removed"),
        (RuntimeError("ticket=secret-proof"), "renewal failed; retrying"),
    ],
)
async def test_renewal_failure_is_reported_without_changing_the_status(
    backend, provisioner, failure: Exception, message: str
) -> None:
    await create(backend)
    provisioner.renew_platform_access.side_effect = failure
    backend._read_sandbox_status = AsyncMock(return_value=backend_module.BackendStatusUpdate(status="READY"))

    update = await backend.read_status(workspace="default", name="srv")

    assert update.status == "READY"
    assert message in update.status_message and "secret-proof" not in update.status_message
    assert grants(backend).by_id


@pytest.mark.parametrize(("status", "released"), [("FAILED", True), ("LOST", False), ("UNKNOWN", False)])
async def test_only_a_finished_deployment_loses_its_grant_on_a_status_read(
    backend, provisioner, status: DeploymentStatus, released: bool
) -> None:
    await create(backend)
    backend._read_sandbox_status = AsyncMock(return_value=backend_module.BackendStatusUpdate(status=status))

    await backend.read_status(workspace="default", name="srv")

    assert (not grants(backend).by_id) == released
    provisioner.renew_platform_access.assert_not_awaited()


async def test_delete_revokes_the_grant_and_removes_the_provider(backend, mock_stub, provisioner) -> None:
    await create(backend)

    update = await backend.delete_deployment("default", "srv")

    assert update.status == "SUCCEEDED"
    assert not grants(backend).by_id and grants(backend).deleted == ["grant-1"]
    provisioner.cleanup.assert_awaited_once_with(
        workload_workspace="default", workload_id=_sandbox_name("default", "srv")
    )


async def test_trusted_header_mode_registers_no_grant(backend, mock_stub, provisioner) -> None:
    with patch.object(backend_module, "is_workload_identity_token_exchange_enabled", return_value=False):
        update = await create(backend)
        backend._read_sandbox_status = AsyncMock(return_value=backend_module.BackendStatusUpdate(status="READY"))
        await backend.read_status(workspace="default", name="srv")

    assert update.status == "STARTING"
    assert not grants(backend).by_id
    request = mock_stub.CreateSandbox.call_args.args[0]
    assert not list(request.spec.providers)
    assert WORKLOAD_DELEGATION_ID_LABEL not in request.labels
    provisioner.prepare_platform_access.assert_not_awaited()
    provisioner.renew_platform_access.assert_not_awaited()
