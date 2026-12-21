# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise controller registration against the real driver and wire messages."""

# ruff: noqa: E402 -- Optional OpenShell dependencies must be checked before driver imports.

import asyncio
import os
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from google.protobuf import json_format
from google.protobuf.message import Message
from pydantic import ValidationError

grpc = pytest.importorskip("grpc")
pytest.importorskip("openshell")

from nemo_deployments_plugin.backends.openshell import authorization as deployment_authorization
from nemo_deployments_plugin.backends.openshell import provisioning as deployment_provisioning
from nemo_deployments_plugin.backends.openshell.credential_driver import wire
from nemo_deployments_plugin.backends.openshell.credential_driver.delegated_access import DelegatedAccessExchange
from nemo_deployments_plugin.backends.openshell.credential_driver.registry import BindingRegistry, ProviderOwner
from nemo_deployments_plugin.backends.openshell.credential_driver.service import CredentialDriver
from nemo_deployments_plugin.backends.openshell.policy import (
    SandboxFilesystem,
    build_sandbox_policy,
    generate_policy_dict,
)
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.jobs import endpoints as jobs_endpoints
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nemo_helix_plugin.jobs.types import HelixJobStatusUpdateRequest, HelixJobTaskUpdate, JobStatusDetailsUpdate
from nemo_helix_plugin.openshell.isolation import (
    bind_platform_access,
    restricted_platform_policy,
    validate_provider_environment,
)
from nemo_helix_plugin.openshell.provider_client import ProviderGatewayClient
from nemo_helix_plugin.openshell.registration import RegistrationDenied, RegistrationTickets
from nemo_helix_plugin.openshell.types import (
    PLATFORM_ACCESS_TOKEN_ENV,
    GatewayCredentialConfig,
    GatewayProviderBinding,
    GatewayWorkload,
    ProviderAccessRevoked,
)
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.core.jobs.controllers.backends.openshell import authorization as job_authorization
from nhx.core.jobs.controllers.backends.openshell import provisioning as job_provisioning
from openshell._proto import datamodel_pb2 as dm
from openshell._proto import openshell_pb2 as pb
from openshell._proto import sandbox_pb2 as sandbox_pb


class Missing(grpc.RpcError):
    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode.NOT_FOUND


class Conflict(grpc.RpcError):
    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode.ABORTED


class Gateway:
    def __init__(self, driver: CredentialDriver) -> None:
        self.driver = driver
        self.providers: dict[str, dm.Provider] = {}
        self.attached: set[str] = set()
        self.phase = pb.SANDBOX_PHASE_READY
        self.detached = False
        self.detached_providers: set[str] = set()
        self.sandbox_version = 1
        self.updates: list[pb.UpdateProviderRequest] = []
        self.profile = pb.ProviderProfile(
            endpoints=[{"host": "service.example"}],
            credentials=[{"env_vars": ["API_TOKEN"]}],
        )

    def channel(
        self, call: Callable[[str, Message], Coroutine[object, object, Message]] | None = None
    ) -> grpc.aio.Channel:
        """In-process async channel for the SDK stub and simulated gateway."""
        dispatch = call or self.call

        def unary_unary(
            path: str,
            *,
            request_serializer: Callable[[Message], bytes],
            response_deserializer: Callable[[bytes], Message],
            _registered_method: bool,
        ) -> Callable[..., Coroutine[object, object, Message]]:
            method = path.rsplit("/", 1)[-1]

            async def invoke(request: Message, *, timeout: float) -> Message:
                assert timeout == 30.0
                decoded_request = type(request).FromString(request_serializer(request))
                response = await dispatch(method, decoded_request)
                return response_deserializer(response.SerializeToString())

            return invoke

        channel = MagicMock(spec=grpc.aio.Channel)
        channel.unary_unary.side_effect = unary_unary
        return channel

    async def call(self, method: str, request: Message) -> Message:
        if method == "GetProviderProfile":
            return pb.ProviderProfileResponse(profile=self.profile)
        if method == "GetProvider":
            assert isinstance(request, pb.GetProviderRequest)
            if request.name not in self.providers:
                raise Missing()
            # The gateway redacts values and hides handles, but preserves the
            # resource version that an update must carry back.
            provider = dm.Provider()
            provider.CopyFrom(self.providers[request.name])
            for key in provider.credential_handles:
                provider.credentials[key] = "********"
            provider.credential_handles.clear()
            return pb.ProviderResponse(provider=provider)
        if method in ("CreateProvider", "UpdateProvider"):
            assert isinstance(request, (pb.CreateProviderRequest, pb.UpdateProviderRequest))
            provider = dm.Provider()
            provider.CopyFrom(request.provider)
            assert all(len(value) <= 63 for value in provider.metadata.labels.values())
            previous = self.providers.get(provider.metadata.name)
            if method == "UpdateProvider":
                assert isinstance(request, pb.UpdateProviderRequest)
                assert previous is not None
                assert provider.metadata.id == previous.metadata.id
                if provider.metadata.resource_version != previous.metadata.resource_version:
                    raise Conflict()
                assert not provider.credential_handles
                # Renewal must not depend on metadata updates being applied.
                provider.metadata.CopyFrom(previous.metadata)
            else:
                provider.metadata.id = "provider-" + provider.metadata.name
            provider.metadata.resource_version += 1
            updated_keys = set(provider.credentials)
            if previous:
                for key, handle in previous.credential_handles.items():
                    provider.credential_handles[key].CopyFrom(handle)
            for key, ticket in provider.credentials.items():
                response = await self.driver._dispatch(
                    "StoreCredential",
                    {
                        "workspace": provider.metadata.workspace,
                        "provider": provider.metadata.name,
                        "provider_id": provider.metadata.id,
                        "credential_key": key,
                        "value": ticket,
                        **(
                            {"existing_handle": {"handle": previous.credential_handles[key].handle}} if previous else {}
                        ),
                    },
                )
                provider.credential_handles[key].CopyFrom(dm.CredentialHandle(**wire.data(response)["handle"]))
            provider.credentials.clear()
            if isinstance(request, pb.UpdateProviderRequest):
                # Credential storage yields; compare against the committed winner.
                if (
                    request.provider.metadata.resource_version
                    != self.providers[provider.metadata.name].metadata.resource_version
                ):
                    raise Conflict()
                self.updates.append(request)
            self.providers[provider.metadata.name] = provider
            if previous:
                for key in updated_keys:
                    handle = previous.credential_handles[key]
                    self.driver.registry.delete(
                        ProviderOwner(
                            workspace=provider.metadata.workspace,
                            provider=provider.metadata.name,
                            provider_id=provider.metadata.id,
                            credential_key=key,
                        ),
                        handle.handle,
                    )
            return pb.ProviderResponse(provider=provider)
        if method == "ListProviders":
            return pb.ListProvidersResponse(providers=list(self.providers.values()), next_page_token="")
        if method == "GetSandbox":
            assert isinstance(request, pb.GetSandboxRequest)
            if request.name in self.attached:
                return pb.SandboxResponse(
                    sandbox=pb.Sandbox(
                        status=pb.SandboxStatus(phase=self.phase),
                        metadata=dm.ObjectMeta(resource_version=self.sandbox_version),
                        spec=pb.SandboxSpec(
                            providers=[] if self.detached else list(set(self.providers) - self.detached_providers)
                        ),
                    )
                )
            raise Missing()
        if method == "DetachSandboxProvider":
            assert isinstance(request, pb.DetachSandboxProviderRequest)
            assert request.sandbox in self.attached
            if request.expected_resource_version != self.sandbox_version:
                raise Conflict()
            self.detached_providers.add(request.provider)
            self.sandbox_version += 1
            return pb.DetachSandboxProviderResponse()
        if method == "DeleteProvider":
            assert isinstance(request, pb.DeleteProviderRequest)
            provider = self.providers.pop(request.name, None)
            if provider is None:
                assert request.allow_missing
                return pb.DeleteProviderResponse()
            for key, handle in provider.credential_handles.items():
                self.driver.registry.delete(
                    ProviderOwner(
                        workspace=provider.metadata.workspace,
                        provider=provider.metadata.name,
                        provider_id=provider.metadata.id,
                        credential_key=key,
                    ),
                    handle.handle,
                )
            return pb.DeleteProviderResponse()
        raise AssertionError(method)


@pytest.fixture(params=["job", "deployment"])
async def setup(tmp_path: Path, monkeypatch, request):
    kind = request.param
    authorization = job_authorization if kind == "job" else deployment_authorization
    provisioning = job_provisioning if kind == "job" else deployment_provisioning
    provisioner_type = (
        job_provisioning.JobProviderProvisioner
        if kind == "job"
        else deployment_provisioning.DeploymentProviderProvisioner
    )
    monkeypatch.setattr(authorization, "platform_auth_enabled", lambda: True)
    requests = []

    def http(request):
        requests.append(request)
        assert not request.url.path.endswith("/access"), "Provisioning must never fetch a secret value"
        if request.url.path.endswith("/has_permissions"):
            return httpx.Response(200, json={"result": {"allowed": True}})
        assert request.url.path.endswith("/secrets/token")
        return httpx.Response(200, json={"id": "token-id", "name": "token", "workspace": "team"})

    async with AsyncSecretsClient(
        base_url="https://helix.example",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(http)),
        owns_http_client=True,
    ) as client:
        tickets = RegistrationTickets(b"k" * 32, "gateway")
        registry = BindingRegistry(tmp_path / "bindings.db", tickets)
        gateway = Gateway(CredentialDriver(registry, client))
        config = GatewayCredentialConfig(
            gateway_id="gateway",
            registration_key_file=tmp_path / "key",
            credential_refresh_verified=True,
            profiles={"service-read": {"workspaces": {"team"}, "credential_keys": {"API_TOKEN"}}},
        )
        provisioner = provisioner_type(config, "gateway-team", gateway.channel(), tickets=tickets)
        kwargs = dict(
            workload_workspace="team",
            workload_id="sandbox-1",
            workload=GatewayWorkload(
                kind=kind,
                workspace="team",
                name="agent",
                id="workload-1",
                attempt_id="attempt-1" if kind == "job" else None,
                step_name="run" if kind == "job" else None,
            ),
            auth_context=AuthContext(principal_id="user-1"),
            secrets_client=client,
            platform_host="helix.example",
        )
        yield SimpleNamespace(
            provisioner=provisioner,
            gateway=gateway,
            registry=registry,
            requests=requests,
            kwargs=kwargs,
            error_type=provisioning.ProviderProvisioningError,
        )


def binding() -> dict[str, GatewayProviderBinding]:
    return {"service": GatewayProviderBinding(profile="service-read", credentials={"API_TOKEN": "team/token"})}


async def test_auth_disabled_provisioning_renewal_and_cleanup(setup):
    setup.gateway.driver.auth_enabled = False
    setup.provisioner.config.renewal_mode = "helix"
    setup.kwargs.update(auth_context=None, auth_enabled=False)
    names = await setup.provisioner.prepare(binding(), **setup.kwargs)
    provider = setup.gateway.providers[names[0]]
    owner = ProviderOwner(
        workspace="gateway-team", provider=names[0], provider_id=provider.metadata.id, credential_key="API_TOKEN"
    )
    handle = provider.credential_handles["API_TOKEN"].handle
    assert setup.registry.resolve(owner, handle).claims.principal_id is None
    setup.gateway.attached.add("sandbox-1")
    setup.provisioner.clock = lambda: 4000000000
    assert await setup.provisioner.prepare(binding(), **setup.kwargs, renew=True) == names
    renewed = setup.gateway.providers[names[0]].credential_handles["API_TOKEN"].handle
    assert renewed == handle
    assert setup.registry.resolve(owner, renewed).claims.principal_id is None
    assert all("X-NHX-Principal-On-Behalf-Of" not in request.headers for request in setup.requests)
    await setup.provisioner.cleanup(workload_workspace="team", workload_id="sandbox-1")
    assert not setup.gateway.providers


async def test_prepare_retry_cleanup_stores_only_reference_metadata(setup):
    names = await setup.provisioner.prepare(binding(), **setup.kwargs)
    assert await setup.provisioner.prepare(binding(), **setup.kwargs) == names
    assert len(setup.requests) == 2
    provider = setup.gateway.providers[names[0]]
    assert not provider.credentials
    owner = ProviderOwner(
        workspace="gateway-team", provider=names[0], provider_id=provider.metadata.id, credential_key="API_TOKEN"
    )
    handle = provider.credential_handles["API_TOKEN"].handle
    grant = setup.registry.resolve(owner, handle)
    assert grant.claims.principal_id == "user-1"
    assert grant.claims.workload == setup.kwargs["workload"]
    assert grant.claims.secret_name == "token"
    await setup.provisioner.cleanup(workload_workspace="other", workload_id="sandbox-1")
    assert names[0] in setup.gateway.providers
    await setup.provisioner.cleanup(workload_workspace="team", workload_id="sandbox-1")
    assert not setup.gateway.providers
    with pytest.raises(RegistrationDenied):
        setup.registry.resolve(owner, handle)


@pytest.mark.parametrize("change", ["unverified", "workspace", "slot", "platform", "principal", "profile"])
async def test_reject_unsupported_bindings_before_registration(setup, change):
    bindings = binding()
    if change == "unverified":
        setup.provisioner.config.credential_refresh_verified = False
    elif change == "workspace":
        setup.kwargs["workload_workspace"] = "other"
    elif change == "slot":
        bindings["service"] = GatewayProviderBinding(profile="service-read", credentials={"OTHER": "team/token"})
    elif change == "platform":
        setup.gateway.profile.endpoints[0].host = "helix.example"
    elif change == "principal":
        setup.kwargs["auth_context"] = None
    else:
        bindings["service"] = GatewayProviderBinding(profile="unknown", credentials={"API_TOKEN": "team/token"})
    with pytest.raises(setup.error_type):
        await setup.provisioner.prepare(bindings, **setup.kwargs)
    assert not setup.gateway.providers
    assert not setup.requests


async def test_recreated_workload_gets_distinct_provider_and_cannot_borrow_existing(setup):
    original = await setup.provisioner.prepare(binding(), **setup.kwargs)
    setup.kwargs["workload"] = setup.kwargs["workload"].model_copy(update={"id": "deployment-2"})
    recreated = await setup.provisioner.prepare(binding(), **setup.kwargs)
    assert original != recreated
    setup.gateway.providers[recreated[0]].metadata.labels["nemo-helix/provider-binding"] = "different-owner"
    with pytest.raises(setup.error_type, match="does not belong"):
        await setup.provisioner.prepare(binding(), **setup.kwargs)


async def test_orphan_sweep_preserves_attached_and_recent_providers(setup):
    now = [1000.0]
    setup.provisioner.clock = lambda: now[0]
    names = await setup.provisioner.prepare(binding(), **setup.kwargs)
    now[0] += 599
    await setup.provisioner.cleanup_unused()
    assert names[0] in setup.gateway.providers
    now[0] += 1
    setup.gateway.attached.add("sandbox-1")
    await setup.provisioner.cleanup_unused()
    assert names[0] in setup.gateway.providers
    setup.gateway.attached.clear()
    await setup.provisioner.cleanup_unused()
    assert not setup.gateway.providers


async def test_renewal_survives_controller_restart_without_fetching_values(setup):
    now = [1000.0]
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: now[0]
    names = await provisioner.prepare(binding(), **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    original = setup.gateway.providers[names[0]]
    for advance, updates in [(9, 0), (1, 1), (2, 1), (7, 1), (1, 2), (10, 3)]:
        now[0] += advance
        # A fresh controller reads durable timing and ownership from the gateway.
        restarted = type(provisioner)(
            provisioner.config,
            provisioner.workspace,
            setup.gateway.channel(),
            tickets=provisioner.tickets,
            clock=lambda: now[0],
        )
        assert await restarted.prepare(binding(), **setup.kwargs, renew=True) == names
        assert len(setup.gateway.updates) == updates
    current = setup.gateway.providers[names[0]]
    assert current.metadata.id == original.metadata.id
    assert current.credential_handles["API_TOKEN"] == original.credential_handles["API_TOKEN"]
    assert current.metadata.resource_version == original.metadata.resource_version + 3
    assert all(
        not update.provider.credentials and not update.provider.credential_handles for update in setup.gateway.updates
    )
    assert len(setup.requests) == 8  # Creator permission and metadata, never /access.
    owner = ProviderOwner(
        workspace=current.metadata.workspace,
        provider=names[0],
        provider_id=current.metadata.id,
        credential_key="API_TOKEN",
    )
    claims = setup.registry.resolve(owner, current.credential_handles["API_TOKEN"].handle).claims
    assert claims.workload == setup.kwargs["workload"]
    assert claims.principal_id == "user-1"
    setup.registry.clock = lambda: claims.binding_expires_at + 1
    assert setup.registry.resolve(owner, original.credential_handles["API_TOKEN"].handle).claims == claims


async def test_concurrent_renewal_uses_gateway_version_and_retry_observes_winner(setup):
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: 1000
    names = await provisioner.prepare(binding(), **setup.kwargs)
    original = setup.gateway.providers[names[0]]
    setup.gateway.attached.add("sandbox-1")
    barrier = asyncio.Barrier(2)

    async def concurrent_call(method: str, request: Message) -> Message:
        response = await setup.gateway.call(method, request)
        if method == "GetProvider":
            assert isinstance(request, pb.GetProviderRequest)
            await barrier.wait()
        return response

    provisioner.clock = lambda: 1010
    provisioner.client = ProviderGatewayClient(setup.gateway.channel(concurrent_call))
    results = await asyncio.gather(
        provisioner.prepare(binding(), **setup.kwargs, renew=True),
        provisioner.prepare(binding(), **setup.kwargs, renew=True),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Conflict) for result in results) == 1
    assert len(setup.gateway.updates) == 1
    provisioner.client = ProviderGatewayClient(setup.gateway.channel())
    await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    assert len(setup.gateway.updates) == 1
    current = setup.gateway.providers[names[0]]
    assert current.credential_handles == original.credential_handles
    owner = ProviderOwner(
        workspace=current.metadata.workspace,
        provider=names[0],
        provider_id=current.metadata.id,
        credential_key="API_TOKEN",
    )
    setup.registry.resolve(owner, original.credential_handles["API_TOKEN"].handle)


async def test_renewal_prefers_config_timestamp_and_preserves_unrelated_config(setup):
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: 1000
    names = await provisioner.prepare(binding(), **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    provider = setup.gateway.providers[names[0]]
    marker = "nemo-helix/renewed"
    provider.metadata.labels[marker] = provider.config.pop(marker)
    provider.config["service-option"] = "preserved"
    provisioner.clock = lambda: 1009
    await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    assert not setup.gateway.updates
    provisioner.clock = lambda: 1010
    await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    updated = setup.gateway.providers[names[0]]
    assert updated.config[marker] == "1010"
    assert updated.config["service-option"] == "preserved"
    assert updated.metadata.labels[marker] == "1000"  # Gateway leaves labels untouched.
    restarted = type(provisioner)(
        provisioner.config,
        provisioner.workspace,
        setup.gateway.channel(),
        tickets=provisioner.tickets,
        clock=lambda: 1012,
    )
    await restarted.prepare(binding(), **setup.kwargs, renew=True)
    assert len(setup.gateway.updates) == 1


@pytest.mark.parametrize("condition", ["detached", "missing", "owner", "profile", "update"])
async def test_failed_renewal_never_recreates_or_advances_committed_state(setup, condition):
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: 1000
    names = await provisioner.prepare(binding(), **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    provider = setup.gateway.providers[names[0]]
    original_handle = provider.credential_handles["API_TOKEN"].handle
    provisioner.clock = lambda: 1010
    if condition == "detached":
        setup.gateway.detached = True
    elif condition == "missing":
        del setup.gateway.providers[names[0]]
    elif condition == "owner":
        provider.metadata.labels["nemo-helix/provider-owner"] = "other"
    elif condition == "profile":
        provisioner.config.profiles.clear()
    elif condition == "update":

        async def fail_update(method: str, request: Message) -> Message:
            if method == "UpdateProvider":
                assert isinstance(request, pb.UpdateProviderRequest)
                raise grpc.RpcError("transient gateway failure")
            return await setup.gateway.call(method, request)

        provisioner.client = ProviderGatewayClient(setup.gateway.channel(fail_update))
    with pytest.raises((setup.error_type, ProviderAccessRevoked, grpc.RpcError)):
        await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    assert provider.config["nemo-helix/renewed"] == "1000"
    assert provider.credential_handles["API_TOKEN"].handle == original_handle
    assert not setup.gateway.updates
    if condition == "missing":
        assert not setup.gateway.providers
    if condition == "update":
        provisioner.client = ProviderGatewayClient(setup.gateway.channel())
        await provisioner.prepare(binding(), **setup.kwargs, renew=True)
        assert len(setup.gateway.updates) == 1


@pytest.mark.parametrize("denial", [PermissionError, PermissionDeniedError, NotFoundError])
@pytest.mark.parametrize("auth_enabled", [True, False])
async def test_denied_provider_is_detached_deleted_and_never_renewed(setup, denial, auth_enabled):
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: 1000
    setup.kwargs.update(auth_enabled=auth_enabled)
    setup.gateway.driver.auth_enabled = auth_enabled
    names = await provisioner.prepare(binding(), **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    provisioner.clock = lambda: 1010
    error = (
        PermissionError()
        if denial is PermissionError
        else denial(httpx.Response(403 if denial is PermissionDeniedError else 404))
    )
    original_authorize = provisioner._authorize_binding
    provisioner._authorize_binding = AsyncMock(side_effect=error)
    with pytest.raises(ProviderAccessRevoked):
        await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    assert set(names) == setup.gateway.detached_providers
    assert not setup.gateway.providers
    assert not setup.gateway.updates[0].provider.credentials  # Intent update never sends redactions or values.
    provisioner._authorize_binding = original_authorize
    with pytest.raises(ProviderAccessRevoked):
        await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    assert not setup.gateway.providers


@pytest.mark.parametrize("failure", ["UpdateProvider", "DetachSandboxProvider", "DeleteProvider"])
async def test_revocation_retries_after_restart(setup, failure):
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: 1000
    names = await provisioner.prepare(binding(), **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    provisioner.clock = lambda: 1010
    provisioner._authorize_binding = AsyncMock(side_effect=PermissionError)

    async def failing_call(method: str, request: Message) -> Message:
        if method == failure:
            raise Conflict()
        return await setup.gateway.call(method, request)

    provisioner.client = ProviderGatewayClient(setup.gateway.channel(failing_call))
    with pytest.raises(Conflict):
        await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    assert names[0] in setup.gateway.providers
    # After intent was committed, restoring permission cannot cancel cleanup.
    if failure != "UpdateProvider":
        provisioner._authorize_binding = AsyncMock(side_effect=AssertionError("must not authorize a revoked provider"))
    restarted = type(provisioner)(
        provisioner.config,
        provisioner.workspace,
        setup.gateway.channel(),
        tickets=provisioner.tickets,
        clock=lambda: 1011,
    )
    restarted._authorize_binding = provisioner._authorize_binding
    with pytest.raises(ProviderAccessRevoked):
        await restarted.prepare(binding(), **setup.kwargs, renew=True)
    assert not setup.gateway.providers
    assert set(names) == setup.gateway.detached_providers


async def test_secret_outage_does_not_remove_provider_and_recovers(setup):
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: 1000
    names = await provisioner.prepare(binding(), **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    provisioner.clock = lambda: 1010
    original_authorize = provisioner._authorize_binding
    provisioner._authorize_binding = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await provisioner.prepare(binding(), **setup.kwargs, renew=True)
    assert names[0] in setup.gateway.providers
    assert not setup.gateway.detached_providers
    assert not setup.gateway.updates
    provisioner._authorize_binding = original_authorize
    assert await provisioner.prepare(binding(), **setup.kwargs, renew=True) == names


async def test_denied_provider_does_not_prevent_other_provider_renewal(setup):
    provisioner = setup.provisioner
    provisioner.config.renewal_mode = "helix"
    provisioner.clock = lambda: 1000
    provisioner.config.profiles["second"] = provisioner.config.profiles["service-read"].model_copy(
        update={"credential_keys": {"OTHER_TOKEN"}}
    )
    setup.gateway.profile.credentials[0].env_vars.append("OTHER_TOKEN")
    bindings = {
        **binding(),
        "second": GatewayProviderBinding(profile="second", credentials={"OTHER_TOKEN": "team/token"}),
    }
    names = await provisioner.prepare(bindings, **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    original_authorize = provisioner._authorize_binding

    async def authorize(scope, **kwargs):
        if scope.credential_key == "OTHER_TOKEN":
            raise PermissionError
        await original_authorize(scope, **kwargs)

    provisioner._authorize_binding = authorize
    provisioner.clock = lambda: 1010
    with pytest.raises(ProviderAccessRevoked):
        await provisioner.prepare(bindings, **setup.kwargs, renew=True)
    # The denied binding sorts first. Processing must continue to the other one.
    assert names[0] in setup.gateway.detached_providers
    assert names[1] in setup.gateway.providers
    assert setup.gateway.providers[names[1]].config["nemo-helix/renewed"] == "1010"


async def test_orphan_sweep_finishes_pending_revocation_without_waiting_for_grace(setup):
    names = await setup.provisioner.prepare(binding(), **setup.kwargs)
    setup.gateway.attached.add("sandbox-1")
    setup.gateway.providers[names[0]].config["nemo-helix/revoked"] = "1"
    await setup.provisioner.cleanup_unused()
    assert not setup.gateway.providers
    assert set(names) == setup.gateway.detached_providers


@pytest.mark.parametrize(
    "mode,phase",
    [("gateway", pb.SANDBOX_PHASE_READY), ("helix", pb.SANDBOX_PHASE_COMPLETED), ("helix", pb.SANDBOX_PHASE_STOPPING)],
)
async def test_renewal_skips_disabled_or_inactive_sandboxes(setup, mode, phase):
    setup.provisioner.config.renewal_mode = mode
    setup.gateway.phase = phase
    setup.gateway.attached.add("sandbox-1")
    assert await setup.provisioner.prepare(binding(), **setup.kwargs, renew=True) == []
    assert not setup.gateway.providers
    assert not setup.requests


def test_policy_allows_workload_operations_without_broad_platform_access():
    policy = build_sandbox_policy(generate_policy_dict(filesystem=SandboxFilesystem(), egress=None))
    restricted = restricted_platform_policy(
        policy,
        host="helix.example",
        port=443,
        workspace="team",
        binaries=["/usr/bin/python"],
        job="job-1",
        attempt="attempt-1",
        step="run",
        fileset="results",
    )
    assert set(restricted.network_policies) == {"nemo_workload"}
    endpoint = restricted.network_policies["nemo_workload"].endpoints[0]
    allowed = {(rule.allow.method, rule.allow.path) for rule in endpoint.rules}
    assert ("GET", "/apis/jobs/v2/workspaces/team/jobs/job-1/steps/run") in allowed
    assert ("POST", "/apis/inference-gateway/v2/workspaces/team/openai/-/v1/chat/completions") in allowed
    assert all("/secrets/" not in path and "/entities/" not in path and "/auth/" not in path for _, path in allowed)
    assert ("POST", "/apis/jobs/v2/workspaces/team/jobs") not in allowed
    # Result saves must not depend on reading the job record: the restricted policy
    # deliberately leaves GET /jobs/{job} out.
    assert ("GET", "/apis/jobs/v2/workspaces/team/jobs/job-1") not in allowed
    # Saving the same result name twice reads the existing record instead of failing.
    assert ("POST", "/apis/jobs/v2/workspaces/team/jobs/job-1/results/*") in allowed
    assert ("GET", "/apis/jobs/v2/workspaces/team/jobs/job-1/results/*") in allowed
    assert restricted.landlock.compatibility == "hard_requirement"

    # Compare the handwritten policy with requests built by the actual client contract.
    requests = [
        jobs_endpoints.update_job_attempt_status_details(
            workspace="team", job="job-1", attempt="attempt-1", body=JobStatusDetailsUpdate({})
        ),
        jobs_endpoints.update_attempt_step_status(
            workspace="team",
            job="job-1",
            attempt="attempt-1",
            name="run",
            body=HelixJobStatusUpdateRequest(status=HelixJobStatus.ACTIVE),
        ),
        jobs_endpoints.update_attempt_step_task(
            workspace="team",
            job="job-1",
            attempt="attempt-1",
            step="run",
            name="*",
            body=HelixJobTaskUpdate(),
        ),
        jobs_endpoints.get_attempt_step_task(
            workspace="team",
            job="job-1",
            attempt="attempt-1",
            step="run",
            name="*",
        ),
    ]
    expected = {(request.method, request.path_template.format(**request.path_params)) for request in requests}
    actual = {
        (method, path)
        for method, path in allowed
        if "/attempts/" in path or path.endswith("/status-details") or method == "PUT" and "/tasks/" in path
    }
    assert actual == expected


def test_policy_preserves_external_access_while_replacing_all_helix_endpoints():
    data = generate_policy_dict(filesystem=SandboxFilesystem(), egress=None)
    data["network_policies"] = {
        "nemo_workload": {
            "name": "user-services",
            "endpoints": [
                {"host": "api.github.com", "port": 443},
                {"host": "HELIX.EXAMPLE.", "port": 443},
            ],
            "binaries": [{"path": "/usr/bin/python"}],
        },
        "other_platform_access": {"endpoints": [{"host": "helix.example", "port": 80}]},
        "packages": {"endpoints": [{"host": "pypi.org", "port": 443}]},
    }
    policy = build_sandbox_policy(data)
    original = policy.SerializeToString()
    restricted = restricted_platform_policy(
        policy, host="helix.example", port=443, workspace="team", binaries=["/usr/bin/python"]
    )
    assert policy.SerializeToString() == original
    assert restricted.network_policies["packages"] == policy.network_policies["packages"]
    expected = type(policy.network_policies["nemo_workload"])()
    expected.CopyFrom(policy.network_policies["nemo_workload"])
    del expected.endpoints[1:]
    assert restricted.network_policies["nemo_workload"] == expected
    assert "other_platform_access" not in restricted.network_policies
    platform = restricted.network_policies["nemo_workload_"].endpoints[0]
    assert platform.host == "helix.example"
    assert platform.port == 443
    assert platform.rules
    assert all("/secrets/" not in rule.allow.path for rule in platform.rules)
    assert restricted.filesystem == policy.filesystem
    assert restricted.process == policy.process


@pytest.mark.parametrize("host", ["*", "*.example", "HELIX.*"])
def test_policy_rejects_wildcard_access_overlapping_helix(host):
    data = generate_policy_dict(filesystem=SandboxFilesystem(), egress=None)
    data["network_policies"] = {"broad": {"endpoints": [{"host": host, "port": 443}]}}
    with pytest.raises(ValueError, match="wildcard network endpoint overlaps Helix"):
        restricted_platform_policy(
            build_sandbox_policy(data), host="helix.example", port=443, workspace="team", binaries=[]
        )


@pytest.mark.parametrize("secret_env,env_names", [({"ALIAS": "token"}, set()), ({}, {"API_TOKEN"})])
def test_reject_provider_secret_env_aliases(secret_env, env_names):
    with pytest.raises(ValueError):
        validate_provider_environment(binding(), workspace="team", secret_env=secret_env, env_names=env_names)


@pytest.mark.parametrize("winner", ["active", "other-profile-workspace", "revoked"])
async def test_concurrent_creation_checks_winner_before_attachment(setup, winner: str) -> None:
    class AlreadyExists(grpc.RpcError):
        def code(self) -> grpc.StatusCode:
            return grpc.StatusCode.ALREADY_EXISTS

    async def concurrent_call(method: str, request: Message) -> Message:
        response = await setup.gateway.call(method, request)
        if method == "CreateProvider":
            assert isinstance(request, pb.CreateProviderRequest)
            provider = setup.gateway.providers[request.provider.metadata.name]
            if winner == "other-profile-workspace":
                provider.profile_workspace = "another-team"
            elif winner == "revoked":
                provider.config["nemo-helix/revoked"] = "1"
            raise AlreadyExists()
        return response

    setup.provisioner.client = ProviderGatewayClient(setup.gateway.channel(concurrent_call))
    if winner == "active":
        assert await setup.provisioner.prepare(binding(), **setup.kwargs) == list(setup.gateway.providers)
    elif winner == "other-profile-workspace":
        with pytest.raises(setup.error_type, match="another binding"):
            await setup.provisioner.prepare(binding(), **setup.kwargs)
        assert setup.gateway.providers  # Never delete another binding.
    else:
        with pytest.raises(ProviderAccessRevoked):
            await setup.provisioner.prepare(binding(), **setup.kwargs)
        assert not setup.gateway.providers


@pytest.mark.parametrize("provisioning", [job_provisioning, deployment_provisioning], ids=["job", "deployment"])
@pytest.mark.parametrize("size", [32, 65536])
def test_registration_key_is_read_through_a_secret_volume_symlink(tmp_path: Path, provisioning, size):
    # A Kubernetes Secret volume: registration.key -> ..data/registration.key, ..data -> ..<timestamp>.
    timestamped = tmp_path / "..2026_01_01_00_00_00.000000000"
    timestamped.mkdir()
    (timestamped / "registration.key").write_bytes(b"k" * size)
    (timestamped / "registration.key").chmod(0o644)
    (tmp_path / "..data").symlink_to(timestamped.name)
    (tmp_path / "registration.key").symlink_to("..data/registration.key")

    assert provisioning.read_registration_key(tmp_path / "registration.key") == b"k" * size


@pytest.mark.parametrize("provisioning", [job_provisioning, deployment_provisioning], ids=["job", "deployment"])
def test_registration_key_may_be_a_root_owned_world_readable_file(tmp_path: Path, provisioning):
    # Secret volume files belong to root, not to the controller user.
    root_owned = Path("/etc/passwd")
    info = root_owned.stat()
    if os.getuid() == 0 or info.st_uid != 0 or info.st_mode & 0o777 != 0o644 or not 32 <= info.st_size <= 65536:
        pytest.skip("needs a non-root test user and a root-owned 0644 /etc/passwd of 32 to 65536 bytes")
    (tmp_path / "registration.key").symlink_to(root_owned)

    assert provisioning.read_registration_key(tmp_path / "registration.key") == root_owned.read_bytes()


@pytest.mark.parametrize("provisioning", [job_provisioning, deployment_provisioning], ids=["job", "deployment"])
@pytest.mark.parametrize(
    "case", ["missing", "dangling-symlink", "directory", "symlinked-directory", "fifo", "empty", "short", "long"]
)
def test_registration_key_must_be_a_regular_file_of_32_to_65536_bytes(tmp_path: Path, provisioning, case):
    path = tmp_path / "registration.key"
    if case == "dangling-symlink":
        path.symlink_to("missing")
    elif case == "directory":
        path.mkdir()
    elif case == "symlinked-directory":
        (tmp_path / "data").mkdir()
        path.symlink_to("data")
    elif case == "fifo":
        os.mkfifo(path)
    elif case != "missing":
        path.write_bytes(b"k" * {"empty": 0, "short": 31, "long": 65537}[case])

    with pytest.raises(provisioning.ProviderProvisioningError):
        provisioning.read_registration_key(path)


async def test_backend_rejects_other_workload_kind_before_registration(setup):
    kind = "job" if setup.kwargs["workload"].kind == "deployment" else "deployment"
    setup.kwargs["workload"] = setup.kwargs["workload"].model_copy(update={"kind": kind})
    with pytest.raises(setup.error_type, match="Expected a"):
        await setup.provisioner.prepare(binding(), **setup.kwargs)
    assert not setup.gateway.providers
    assert not setup.requests


PROOF = "nhx_obo_v1.ZGVsZWdhdGlvbg.c2VjcmV0LXByb29mLW5ldmVyLWxvZy10aGlz"


def platform_access(setup, *, profile: dict | None = None) -> dict:
    """Configure an approved platform access profile and return the provisioner arguments."""

    def discovery_only(request: httpx.Request) -> httpx.Response:
        # Registration checks that Helix runs token exchange. It must never exchange the proof.
        assert (request.method, request.url.path) == ("GET", "/apis/auth/discovery")
        oidc = {
            "workload_token_exchange_enabled": True,
            "workload_client_id": "nemo-helix-workload",
            "workload_token_endpoint": "https://helix.example/apis/auth/token",
        }
        return httpx.Response(200, json={"auth_enabled": True, "oidc": oidc})

    setup.gateway.driver.delegated_access = DelegatedAccessExchange(
        "https://helix.example", httpx.AsyncClient(transport=httpx.MockTransport(discovery_only))
    )
    setup.provisioner.config.platform_profile = "helix-platform"
    setup.gateway.profile = pb.ProviderProfile(
        **(
            profile
            or {
                "credentials": [
                    {"env_vars": [PLATFORM_ACCESS_TOKEN_ENV], "auth_style": "bearer", "stable_placeholder": True}
                ]
            }
        )
    )
    return {key: setup.kwargs[key] for key in ("workload_workspace", "workload_id", "workload", "auth_context")}


def platform_claims(setup, name: str):
    provider = setup.gateway.providers[name]
    owner = ProviderOwner(
        workspace="gateway-team",
        provider=name,
        provider_id=provider.metadata.id,
        credential_key=PLATFORM_ACCESS_TOKEN_ENV,
    )
    handle = provider.credential_handles[PLATFORM_ACCESS_TOKEN_ENV].handle
    return owner, handle, setup.registry.resolve(owner, handle).claims


async def test_platform_access_provider_hands_the_proof_only_to_the_driver(setup):
    kwargs = platform_access(setup)

    name = await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)

    provider = setup.gateway.providers[name]
    assert provider.type == "helix-platform"
    _owner, _handle, claims = platform_claims(setup, name)
    assert claims.workload_proof == PROOF
    assert (claims.secret_workspace, claims.secret_name) == (None, None)
    assert claims.principal_id == "user-1"
    assert claims.workload == kwargs["workload"]
    # The gateway record carries ownership labels and a handle, never the proof.
    assert PROOF not in str(provider)
    assert provider.metadata.labels["nemo-helix/sandbox"] == "sandbox-1"
    assert not setup.requests, "Platform access reads no secret and asks no PDP"


@pytest.mark.parametrize(
    "profile",
    [
        {
            "endpoints": [{"host": "helix.example"}],
            "credentials": [{"env_vars": ["NHX_PLATFORM_ACCESS_TOKEN"], "auth_style": "bearer"}],
        },
        {"credentials": [{"env_vars": ["API_TOKEN"], "auth_style": "bearer"}]},
        {
            "credentials": [
                {"env_vars": ["NHX_PLATFORM_ACCESS_TOKEN"], "auth_style": "header", "header_name": "X-Token"}
            ]
        },
        {"credentials": [{"env_vars": ["NHX_PLATFORM_ACCESS_TOKEN"], "auth_style": "bearer", "token_grant": {}}]},
        {"credentials": [{"env_vars": ["NHX_PLATFORM_ACCESS_TOKEN"], "auth_style": "bearer", "refresh": {}}]},
        {
            "credentials": [
                {"env_vars": ["NHX_PLATFORM_ACCESS_TOKEN"], "auth_style": "bearer"},
                {"env_vars": ["OTHER"], "auth_style": "bearer"},
            ]
        },
    ],
)
async def test_platform_access_requires_an_endpointless_static_bearer_profile(setup, profile):
    kwargs = platform_access(setup, profile=profile)
    with pytest.raises(setup.error_type, match="platform access profile"):
        await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    assert not setup.gateway.providers


@pytest.mark.parametrize(("renewal_mode", "accepted"), [("helix", False), ("gateway", True)])
async def test_helix_renewal_requires_a_stable_platform_placeholder(setup, renewal_mode, accepted):
    """The workload captures its placeholder once, so it must survive the provider updates Helix renewal makes."""
    kwargs = platform_access(
        setup, profile={"credentials": [{"env_vars": [PLATFORM_ACCESS_TOKEN_ENV], "auth_style": "bearer"}]}
    )
    setup.provisioner.config.renewal_mode = renewal_mode
    if accepted:
        await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    else:
        with pytest.raises(setup.error_type, match="stable_placeholder"):
            await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    assert bool(setup.gateway.providers) == accepted


async def test_platform_provider_name_is_distinct_from_a_secret_provider_aliased_platform_access(setup):
    (secret_provider,) = await setup.provisioner.prepare({"platform-access": binding()["service"]}, **setup.kwargs)

    platform_provider = await setup.provisioner.prepare_platform_access(proof=PROOF, **platform_access(setup))

    assert platform_provider != secret_provider
    assert set(setup.gateway.providers) == {secret_provider, platform_provider}


@pytest.mark.parametrize("change", ["unconfigured", "service-creator", "no-creator", "other-kind", "other-workspace"])
async def test_platform_access_rejects_incomplete_context_before_registration(setup, change):
    kwargs = platform_access(setup)
    if change == "unconfigured":
        setup.provisioner.config.platform_profile = None
    elif change == "service-creator":
        kwargs["auth_context"] = AuthContext(principal_id="service:jobs")
    elif change == "no-creator":
        kwargs["auth_context"] = None
    elif change == "other-kind":
        kind = "job" if kwargs["workload"].kind == "deployment" else "deployment"
        kwargs["workload"] = kwargs["workload"].model_copy(update={"kind": kind})
    else:
        setup.provisioner.config.platform_profile_workspace = "another-gateway-workspace"
    with pytest.raises(setup.error_type):
        await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    assert not setup.gateway.providers


async def test_leftover_platform_provider_is_replaced_and_its_proof_stops_resolving(setup):
    kwargs = platform_access(setup)
    name = await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    old_owner, old_handle, _claims = platform_claims(setup, name)
    new_proof = PROOF[:-4] + "bmV3"

    assert await setup.provisioner.prepare_platform_access(proof=new_proof, **kwargs) == name

    assert list(setup.gateway.providers) == [name]
    _owner, _handle, claims = platform_claims(setup, name)
    assert claims.workload_proof == new_proof
    with pytest.raises(RegistrationDenied):
        setup.registry.resolve(old_owner, old_handle)


async def test_cleanup_removes_the_platform_provider_and_its_proof(setup):
    kwargs = platform_access(setup)
    name = await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    owner, handle, _claims = platform_claims(setup, name)

    await setup.provisioner.cleanup(workload_workspace="team", workload_id="sandbox-1")

    assert not setup.gateway.providers
    with pytest.raises(RegistrationDenied):
        setup.registry.resolve(owner, handle)


@pytest.mark.parametrize(
    ("condition", "updates"),
    [("due", 1), ("recent", 0), ("gateway-mode", 0), ("provisioning", 1), ("stopping", 0)],
)
async def test_platform_access_renewal_bumps_the_provider_without_resending_anything(setup, condition, updates):
    kwargs = platform_access(setup)
    setup.provisioner.config.renewal_mode = "gateway" if condition == "gateway-mode" else "helix"
    name = await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    _owner, handle, _claims = platform_claims(setup, name)
    setup.gateway.attached.add("sandbox-1")
    if condition == "provisioning":
        # A slow image pull can outlast the first token, so renewal does not wait for READY.
        setup.gateway.phase = pb.SANDBOX_PHASE_PROVISIONING
    elif condition == "stopping":
        setup.gateway.phase = pb.SANDBOX_PHASE_STOPPING
    if condition != "recent":
        setup.provisioner.clock = lambda: 4000000000

    await setup.provisioner.renew_platform_access(**kwargs)

    assert len(setup.gateway.updates) == updates
    for update in setup.gateway.updates:
        assert not update.provider.credentials and not update.provider.credential_handles
    # Renewal keeps the handle, so the same proof binding keeps resolving.
    assert setup.gateway.providers[name].credential_handles[PLATFORM_ACCESS_TOKEN_ENV].handle == handle


@pytest.mark.parametrize(("token_ttl", "elapsed", "updates"), [(300, 134, 0), (300, 135, 1), (90, 29, 0), (90, 30, 1)])
async def test_platform_access_is_renewed_at_half_the_served_token_lifetime(
    setup, monkeypatch, token_ttl, elapsed, updates
):
    """Each renewal closes the sandbox's open connections, so it follows the token, not the secret interval."""
    kwargs = platform_access(setup)
    setup.provisioner.config.renewal_mode = "helix"
    setup.provisioner.clock = lambda: 1000
    await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    setup.gateway.attached.add("sandbox-1")
    for module in (job_provisioning, deployment_provisioning):
        monkeypatch.setattr(module, "get_workload_access_token_ttl_seconds", lambda: token_ttl)
    setup.provisioner.clock = lambda: 1000 + elapsed

    await setup.provisioner.renew_platform_access(**kwargs)

    assert len(setup.gateway.updates) == updates


@pytest.mark.parametrize("loss", ["deleted", "detached"])
async def test_platform_access_is_never_recreated_by_renewal(setup, loss):
    kwargs = platform_access(setup)
    setup.provisioner.config.renewal_mode = "helix"
    name = await setup.provisioner.prepare_platform_access(proof=PROOF, **kwargs)
    setup.gateway.attached.add("sandbox-1")
    setup.provisioner.clock = lambda: 4000000000
    if loss == "deleted":
        del setup.gateway.providers[name]
    else:
        setup.gateway.detached = True

    with pytest.raises(ProviderAccessRevoked):
        await setup.provisioner.renew_platform_access(**kwargs)

    assert not setup.gateway.updates
    assert (name in setup.gateway.providers) == (loss == "detached")


def test_credential_config_needs_an_injection_profile_or_a_platform_profile(tmp_path):
    base = {"gateway_id": "gateway", "registration_key_file": tmp_path / "key"}

    assert GatewayCredentialConfig.model_validate({**base, "platform_profile": "helix-platform"}).profiles == {}
    with pytest.raises(ValidationError, match="platform_profile"):
        GatewayCredentialConfig.model_validate(base)


def platform_policy(**endpoint: object) -> sandbox_pb.SandboxPolicy:
    return json_format.ParseDict(
        {
            "network_policies": {
                "helix": {"endpoints": [{"host": "Helix.Example.", "port": 8443, "protocol": "rest", **endpoint}]},
                "other": {
                    "endpoints": [{"host": "service.example", "port": 8443}, {"host": "helix.example", "port": 9000}]
                },
            }
        },
        sandbox_pb.SandboxPolicy(),
    )


def test_platform_access_binds_only_the_helix_endpoint():
    policy = platform_policy()

    bound = bind_platform_access(policy, host="helix.example", port=8443, provider="nhx-platform")

    providers = {
        (endpoint.host, endpoint.port): endpoint.credential_binding.provider
        for rule in bound.network_policies.values()
        for endpoint in rule.endpoints
    }
    assert providers == {
        ("Helix.Example.", 8443): "nhx-platform",
        ("service.example", 8443): "",
        ("helix.example", 9000): "",
    }
    assert policy == platform_policy(), "The executor's shared policy is not modified"


@pytest.mark.parametrize(
    "policy",
    [
        platform_policy(tls="NETWORK_TLS_MODE_SKIP"),
        platform_policy(tls="NETWORK_TLS_MODE_PASSTHROUGH"),
        sandbox_pb.SandboxPolicy(),
    ],
)
def test_platform_access_refuses_an_uninspected_or_missing_helix_endpoint(policy):
    with pytest.raises(ValueError, match="Helix endpoint"):
        bind_platform_access(policy, host="helix.example", port=8443, provider="nhx-platform")
