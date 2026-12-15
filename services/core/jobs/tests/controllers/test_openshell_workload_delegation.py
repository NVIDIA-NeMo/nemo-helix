# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenShell job steps under workload token exchange: grant, provider, sandbox binding and release."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import pytest

pytest.importorskip("openshell")

import grpc
from nemo_helix_plugin.auth.workload_delegations import (
    SyncWorkloadDelegationStore,
    WorkloadDelegationAlreadyActiveError,
    WorkloadDelegationConflictError,
    WorkloadDelegationEntity,
    docker_delegation_name,
    parse_opaque_docker_proof_token,
    verify_opaque_docker_proof_token_hash,
)
from nemo_helix_plugin.jobs.types import AuthContext, HelixJobStepWithContext
from nemo_helix_plugin.openshell.types import GatewayProviderBinding, ProviderAccessRevoked
from nhx.common.jobs.schemas import HelixJobStatus
from nhx.core.jobs.controllers.backends.openshell import OpenShellJobExecutionProfileConfig
from nhx.core.jobs.controllers.backends.openshell import backend as backend_module
from nhx.core.jobs.controllers.backends.openshell.backend import (
    WORKLOAD_DELEGATION_ID_LABEL,
    OpenShellJobBackend,
    _platform_access_command,
    _sandbox_name,
)
from openshell import SandboxRef, SandboxStatusRef
from openshell._proto import openshell_pb2 as pb

PROVIDER = "nhx-platform-access"
SANDBOX_ID = "sandbox-uuid-1"
CREDENTIALS = {
    "gateway_id": "gateway",
    "registration_key_file": "/run/key",
    "credential_refresh_verified": True,
    "renewal_mode": "helix",
    "platform_profile": "helix-platform",
    "profiles": {"service-read": {"workspaces": ["default"], "credential_keys": ["API_TOKEN"]}},
}


class RpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode) -> None:
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return "gateway detail"


class Grants(SyncWorkloadDelegationStore):
    """In-memory stand-in for the delegation store: one active grant per name, write-once binding."""

    def __init__(self) -> None:
        self.by_id: dict[str, WorkloadDelegationEntity] = {}
        self.deleted: list[str] = []
        self.fail_bind = False

    def register(
        self, entity: WorkloadDelegationEntity, *, require_opaque_subject_token_hash: bool = False
    ) -> WorkloadDelegationEntity:
        assert require_opaque_subject_token_hash and entity.opaque_subject_token_hash
        if self.get(entity.name) is not None:
            raise WorkloadDelegationAlreadyActiveError("active")
        saved = entity.model_copy()
        saved._id = f"grant-{len(self.by_id) + len(self.deleted) + 1}"
        self.by_id[saved.id] = saved
        return saved

    def get(self, name: str) -> WorkloadDelegationEntity | None:
        return next((grant for grant in self.by_id.values() if grant.name == name), None)

    def bind_docker_container(self, delegation_id: str, container_id: str) -> WorkloadDelegationEntity:
        grant = self.by_id[delegation_id]
        if self.fail_bind or grant.docker_container_id not in (None, container_id):
            raise WorkloadDelegationConflictError("bound elsewhere")
        grant.docker_container_id = container_id
        return grant

    def revoke_by_id(self, delegation_id: str) -> None:
        if self.by_id.pop(delegation_id, None) is not None:
            self.deleted.append(delegation_id)


def sandbox(step: HelixJobStepWithContext, *, sandbox_id: str = SANDBOX_ID, grant_id: str | None = None) -> Any:
    labels = {WORKLOAD_DELEGATION_ID_LABEL: grant_id} if grant_id else {}
    name = _sandbox_name(step.workspace, step.job, step.attempt_id, step.name)
    return pb.Sandbox(
        metadata={"id": sandbox_id, "name": name, "labels": labels},
        spec={"providers": [PROVIDER]},
        status={"phase": pb.SANDBOX_PHASE_READY},
    )


@pytest.fixture
def step(test_step_pending: HelixJobStepWithContext) -> HelixJobStepWithContext:
    step = test_step_pending.model_copy(deep=True)
    step.auth_context = AuthContext(principal_id="creator@example.com", principal_groups=["editors"])
    return step


class Backend(OpenShellJobBackend):
    _workload_delegation_store: Grants


@pytest.fixture
def backend(mock_nemo_client, mock_platform_config, request):
    """A backend in workload token mode whose platform URL is HTTPS."""
    overrides = getattr(request, "param", {})
    config = OpenShellJobExecutionProfileConfig.model_validate({"gateway_credentials": CREDENTIALS, **overrides})
    platform = mock_platform_config.model_copy(
        update={"base_url": "https://helix.example:8443", "files_url": "https://helix.example:8443"}
    )
    with (
        patch.object(backend_module, "get_platform_config", return_value=platform),
        patch.object(backend_module, "platform_auth_enabled", return_value=True),
        patch.object(backend_module, "is_workload_identity_token_exchange_enabled", return_value=True),
    ):
        backend = Backend(mock_nemo_client, config, profile_name="default")
        backend._client = MagicMock()
        backend._client.get_sandbox.side_effect = RpcError(grpc.StatusCode.NOT_FOUND)
        backend._client.create.return_value = SandboxRef(
            id=SANDBOX_ID,
            name="sandbox",
            workspace="default",
            status=SandboxStatusRef(phase=pb.SANDBOX_PHASE_PROVISIONING, current_policy_version=0),
            labels={},
        )
        backend._workload_delegation_store = Grants()
        backend._prepare_platform_access = AsyncMock(return_value=PROVIDER)
        backend._renew_platform_access = AsyncMock()
        backend._cleanup_providers = AsyncMock()
        yield backend


def grant_name(step: HelixJobStepWithContext) -> str:
    return docker_delegation_name(
        workload_workspace=step.workspace, job_id=step.job, attempt_id=step.attempt_id, step_id=step.id
    )


def test_schedule_registers_a_grant_and_keeps_the_proof_out_of_the_sandbox(backend, step) -> None:
    result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.PENDING
    grants = backend._workload_delegation_store
    (grant,) = grants.by_id.values()
    assert grant.opaque_subject_token_hash is not None
    assert (grant.name, grant.job_id, grant.attempt_id, grant.step_id) == (
        grant_name(step),
        step.job,
        step.attempt_id,
        step.id,
    )
    assert grant.auth_context.principal_id == "creator@example.com"
    # The grant is bound to the ID the gateway minted, not to a name or label.
    assert grant.docker_container_id == SANDBOX_ID

    proof = backend._prepare_platform_access.await_args.args[2]
    assert verify_opaque_docker_proof_token_hash(
        parse_opaque_docker_proof_token(proof).secret, grant.opaque_subject_token_hash
    )
    created = backend._client.create.call_args.kwargs
    spec = created["spec"]
    assert proof not in str(spec) and proof not in str(created["labels"])
    assert created["labels"][WORKLOAD_DELEGATION_ID_LABEL] == grant.id
    assert list(spec.providers) == [PROVIDER]
    bound = [
        endpoint
        for rule in spec.policy.network_policies.values()
        for endpoint in rule.endpoints
        if endpoint.credential_binding.provider
    ]
    assert [(endpoint.host, endpoint.credential_binding.provider) for endpoint in bound] == [
        ("host.docker.internal", PROVIDER)
    ]
    # The launcher reads a placeholder file; no creator identity is placed in the environment.
    assert spec.environment["NHX_ACCESS_TOKEN_FILE"] == "/tmp/nhx-platform-access/token"
    assert not any(key.startswith("NHX_PRINCIPAL") for key in spec.environment)
    base_url = urlsplit(spec.environment["NHX_BASE_URL"])
    assert (base_url.scheme, base_url.hostname) == ("https", "host.docker.internal")
    assert list(spec.command[:2]) == ["/bin/sh", "-c"]
    assert '"$NHX_PLATFORM_ACCESS_TOKEN"' in spec.command[2] and 'exec "$@"' in spec.command[2]


def test_platform_access_wrapper_keeps_the_token_private_without_changing_the_step_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "access" / "token"
    monkeypatch.setattr(backend_module, "_PLATFORM_ACCESS_TOKEN_FILE", str(token_file))

    step = subprocess.run(
        _platform_access_command(["/bin/sh", "-c", "umask"]),
        env={"NHX_PLATFORM_ACCESS_TOKEN": "placeholder", "PATH": "/usr/bin:/bin"},
        umask=0o022,
        capture_output=True,
        text=True,
        check=True,
    )

    assert token_file.read_text() == "placeholder"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
    # The step's own files keep the image's default permissions.
    assert step.stdout.strip() == "0022"


@pytest.mark.parametrize(
    ("backend", "creator", "expected"),
    [
        ({}, False, "creator's auth context"),
        ({"gateway_credentials": None}, True, "platform_profile"),
        ({"gateway_credentials": {**CREDENTIALS, "platform_profile": None}}, True, "platform_profile"),
        (
            {"gateway_credentials": {**CREDENTIALS, "credential_refresh_verified": False}},
            True,
            "credential_refresh_verified",
        ),
        ({"platform_egress": {"tls": "skip"}}, True, "TLS inspection"),
    ],
    indirect=["backend"],
)
def test_schedule_fails_closed_before_creating_anything(backend, step, creator: bool, expected: str) -> None:
    if not creator:
        step.auth_context = None

    result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.ERROR
    assert expected in result.status_details["message"]
    assert not backend._workload_delegation_store.by_id
    backend._prepare_platform_access.assert_not_awaited()
    backend._client.create.assert_not_called()


def test_schedule_requires_an_https_platform_url(backend, step, mock_platform_config) -> None:
    with patch.object(backend_module, "get_platform_config", return_value=mock_platform_config):
        result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.ERROR
    assert "HTTPS platform URL" in result.status_details["message"]
    assert not backend._workload_delegation_store.by_id
    backend._client.create.assert_not_called()


def test_an_active_grant_is_never_replaced(backend, step) -> None:
    grants = backend._workload_delegation_store
    backend.schedule(step.step_spec.executor, step)
    (first,) = grants.by_id.values()
    backend._client.create.reset_mock()
    backend._prepare_platform_access.reset_mock()

    # The sandbox is gone but the grant is still active: a second schedule must not take it over.
    result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.ERROR
    assert "already active" in result.status_details["message"]
    assert list(grants.by_id.values()) == [first] and not grants.deleted
    backend._prepare_platform_access.assert_not_awaited()
    backend._client.create.assert_not_called()


@pytest.mark.parametrize("failure", ["provider", "create-rpc", "bind"])
def test_partial_provisioning_revokes_the_exact_grant(backend, step, failure: str) -> None:
    grants = backend._workload_delegation_store
    if failure == "provider":
        backend._prepare_platform_access.side_effect = RuntimeError("ticket=secret-proof")
    elif failure == "create-rpc":
        backend._client.create.side_effect = RpcError(grpc.StatusCode.UNAVAILABLE)
    else:
        grants.fail_bind = True

    result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.ERROR
    assert "secret-proof" not in str(result)
    assert not grants.by_id and grants.deleted == ["grant-1"]
    backend._cleanup_providers.assert_awaited_once()
    assert backend._client.create.called == (failure != "provider")
    # A sandbox that started without a bound grant is deleted rather than left running.
    assert backend._client.delete.called == (failure == "bind")


def test_lost_create_response_binds_the_existing_sandbox_without_a_new_proof(backend, step) -> None:
    grants = backend._workload_delegation_store
    backend.schedule(step.step_spec.executor, step)
    (grant,) = grants.by_id.values()
    grant.docker_container_id = None  # The first schedule died before it could bind.
    backend._client.get_sandbox.side_effect = None
    backend._client.get_sandbox.return_value = sandbox(step, grant_id=grant.id)
    backend._client.create.reset_mock()
    backend._prepare_platform_access.reset_mock()

    result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.PENDING
    assert grant.docker_container_id == SANDBOX_ID
    backend._prepare_platform_access.assert_not_awaited()
    backend._client.create.assert_not_called()


@pytest.mark.parametrize("mismatch", ["copied-label", "bound-elsewhere", "no-grant", "other-step"])
def test_existing_sandbox_is_not_adopted_on_a_label_alone(backend, step, mismatch: str) -> None:
    grants = backend._workload_delegation_store
    backend.schedule(step.step_spec.executor, step)
    (grant,) = grants.by_id.values()
    grant.docker_container_id = None
    existing = sandbox(step, grant_id=grant.id)
    if mismatch == "copied-label":
        existing = sandbox(step, grant_id="grant-of-another-workload")
    elif mismatch == "bound-elsewhere":
        grant.docker_container_id = "another-sandbox-uuid"
    elif mismatch == "no-grant":
        grants.revoke_by_id(grant.id)
    else:
        grant.step_id = "another-step"
    backend._client.get_sandbox.side_effect = None
    backend._client.get_sandbox.return_value = existing
    backend._client.create.reset_mock()

    result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.ERROR
    assert "without this step's workload delegation" in result.status_details["message"]
    assert grant.docker_container_id in (None, "another-sandbox-uuid")
    backend._client.create.assert_not_called()


@pytest.mark.parametrize(
    ("live_sandbox_id", "terminal", "released"),
    [
        (SANDBOX_ID, True, True),
        (None, True, True),  # The sandbox is already gone.
        ("replacement-sandbox-uuid", True, False),  # Another execution now holds the name.
        (SANDBOX_ID, False, False),
    ],
)
def test_sync_releases_the_grant_only_for_its_own_finished_sandbox(
    backend, step, live_sandbox_id: str | None, terminal: bool, released: bool
) -> None:
    grants = backend._workload_delegation_store
    backend.schedule(step.step_spec.executor, step)
    (grant,) = grants.by_id.values()
    backend._sync_sandbox = MagicMock(
        return_value=backend_module.JobUpdate(
            status=HelixJobStatus.COMPLETED if terminal else HelixJobStatus.ACTIVE, status_details={}
        )
    )
    if live_sandbox_id is not None:
        backend._client.get_sandbox.side_effect = None
        backend._client.get_sandbox.return_value = sandbox(step, sandbox_id=live_sandbox_id, grant_id=grant.id)

    backend.sync(step)

    assert (grant.id in grants.deleted) == released
    assert (grant.id in grants.by_id) != released


@pytest.mark.parametrize("failure", [ProviderAccessRevoked("removed"), RuntimeError("gateway unavailable")])
def test_a_failed_secret_renewal_does_not_stop_platform_access_renewal(backend, step, failure: Exception) -> None:
    step.step_spec.gateway_providers = {
        "service": GatewayProviderBinding(profile="service-read", credentials={"API_TOKEN": "default/token"})
    }
    backend._client.get_sandbox.side_effect = None
    backend._client.get_sandbox.return_value = sandbox(step, grant_id="grant-1")
    backend._prepare_providers = AsyncMock(side_effect=failure)

    update = backend.sync(step)

    backend._renew_platform_access.assert_awaited_once()
    # The step still reports the secret provider's problem.
    assert update.status_details["message"].startswith("Gateway ")


def test_both_renewal_problems_are_reported(backend, step) -> None:
    step.step_spec.gateway_providers = {
        "service": GatewayProviderBinding(profile="service-read", credentials={"API_TOKEN": "default/token"})
    }
    backend._client.get_sandbox.side_effect = None
    backend._client.get_sandbox.return_value = sandbox(step, grant_id="grant-1")
    backend._prepare_providers = AsyncMock(side_effect=ProviderAccessRevoked("removed"))
    backend._renew_platform_access = AsyncMock(side_effect=RuntimeError("gateway unavailable"))

    message = backend.sync(step).status_details["message"]

    assert "Gateway provider access was removed" in message
    assert "Platform access renewal failed" in message


def test_platform_access_is_renewed_while_the_sandbox_is_provisioning(backend, step) -> None:
    """A slow image pull can outlast the first token, so renewal does not wait for READY."""
    provisioning = sandbox(step, grant_id="grant-1")
    provisioning.status.phase = pb.SANDBOX_PHASE_PROVISIONING
    backend._client.get_sandbox.side_effect = None
    backend._client.get_sandbox.return_value = provisioning

    assert backend.sync(step).status == HelixJobStatus.PENDING

    backend._renew_platform_access.assert_awaited_once()


def test_release_failure_is_left_to_the_delegation_sweep(backend, step) -> None:
    backend.schedule(step.step_spec.executor, step)
    backend._client.get_sandbox.side_effect = RpcError(grpc.StatusCode.UNAVAILABLE)
    backend._sync_sandbox = MagicMock(
        return_value=backend_module.JobUpdate(status=HelixJobStatus.ERROR, status_details={})
    )

    assert backend.sync(step).status == HelixJobStatus.ERROR
    assert backend._workload_delegation_store.by_id


def test_trusted_header_mode_registers_no_grant(backend, step) -> None:
    with patch.object(backend_module, "is_workload_identity_token_exchange_enabled", return_value=False):
        result = backend.schedule(step.step_spec.executor, step)

    assert result.status == HelixJobStatus.PENDING
    assert not backend._workload_delegation_store.by_id
    spec = backend._client.create.call_args.kwargs["spec"]
    assert "NHX_ACCESS_TOKEN_FILE" not in spec.environment
    assert not list(spec.providers)
    assert WORKLOAD_DELEGATION_ID_LABEL not in backend._client.create.call_args.kwargs["labels"]
