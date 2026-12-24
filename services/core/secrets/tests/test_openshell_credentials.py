# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import NotFoundError, PermissionDeniedError
from nemo_helix_plugin.openshell.registration import BindingScope, RegistrationTickets
from nemo_helix_plugin.openshell.types import GatewayWorkload
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nemo_helix_plugin.secrets.owned import (
    DEFAULT_OWNED_SECRETS_WORKSPACE,
    DRIVER_PRINCIPAL,
    AsyncOpenShellSecretsClient,
    OpenShellBindingRead,
    OwnedCredentialCreate,
    OwnedCredentialLookup,
)
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceRequest
from nhx.common.auth import AuthClient, Principal, get_auth_client
from nhx.common.auth.models import AuthContext
from nhx.common.auth.workload_tokens import resolve_workload_access_token
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import AuthConfig, Configuration
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig
from nhx.common.service.dependencies import get_entity_client, get_nemo_client
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.secrets.api.v2.secrets import openshell_bindings, owned
from nhx.core.secrets.config import OpenShellLegacyCredential, SecretsServiceConfig
from nhx.core.secrets.service import SecretsService
from nhx.testing import ClientContext, create_test_client
from pydantic import SecretStr

WORKSPACE = DEFAULT_OWNED_SECRETS_WORKSPACE
CREDENTIAL = SecretStr("synthetic-openshell-credential")
KEY = b"synthetic-gateway-registration-key"
CREATOR = "account:synthetic-creator"
ORIGIN = "http://127.0.0.1"


def _locator() -> OwnedCredentialLookup:
    return OwnedCredentialLookup(
        gateway="gateway",
        owner_workspace="gateway-ws",
        provider="sandbox-ssh-sandbox-id",
        provider_id="sandbox-id",
        slot="SSH_HOST_PRIVATE_KEY",
        handle="owned-v1-" + "a" * 43,
        capability=SecretStr("1" * 64),
    )


@pytest.mark.asyncio
async def test_owned_value_uses_private_storage(client_context: ClientContext) -> None:
    await AsyncWorkspacesClient.from_client(client_context.async_client).create_workspace(
        body=CreateWorkspaceRequest(name=WORKSPACE)
    )
    client = AsyncOpenShellSecretsClient.from_client(client_context.async_client)
    locator = _locator()
    create = OwnedCredentialCreate.model_validate({**locator.model_dump(exclude={"legacy_name"}), "value": CREDENTIAL})
    await client.create_owned_credential(workspace=WORKSPACE, body=create)
    assert (await client.access_owned_credential(workspace=WORKSPACE, body=locator)).data().value == CREDENTIAL

    for foreign in (
        locator.model_copy(update={"provider_id": "foreign"}),
        locator.model_copy(update={"capability": SecretStr("2" * 64)}),
    ):
        with pytest.raises(NotFoundError, match="Owned credential not found"):
            await client.access_owned_credential(workspace=WORKSPACE, body=foreign)
    with pytest.raises(PermissionDeniedError):
        await client.access_owned_credential(workspace="default", body=locator)
    with pytest.raises(NotFoundError):
        await AsyncSecretsClient.from_client(client_context.async_client).access_secret(
            workspace=WORKSPACE, name=locator.storage_name(WORKSPACE)
        )
    entities = client_context.test_client.get(
        f"/apis/entities/v2/workspaces/{WORKSPACE}/entities/openshell_owned_credential",
        headers={"X-NHX-Principal-Id": "service:other"},
    )
    assert entities.status_code == 403
    assert CREDENTIAL.get_secret_value() not in entities.text
    await client.delete_owned_credential(workspace=WORKSPACE, body=locator)
    with pytest.raises(NotFoundError, match="Owned credential not found"):
        await client.access_owned_credential(workspace=WORKSPACE, body=locator)


@pytest.mark.asyncio
async def test_legacy_migration_pins_source_id_and_owner(
    client_context: ClientContext, service_config: SecretsServiceConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owned, "get_service_config", lambda _: service_config)
    await AsyncWorkspacesClient.from_client(client_context.async_client).create_workspace(
        body=CreateWorkspaceRequest(name=WORKSPACE)
    )
    client = AsyncOpenShellSecretsClient.from_client(client_context.async_client)
    legacy = AsyncSecretsClient.from_client(client_context.async_client)
    legacy_name = "credential-" + "a" * 48
    locator = _locator().model_copy(update={"legacy_name": legacy_name})
    body = HelixSecretCreateRequest(name=legacy_name, value=CREDENTIAL)
    source = (await legacy.create_secret(workspace=WORKSPACE, body=body)).data()
    assert source.id is not None
    with pytest.raises(PermissionDeniedError):
        await client.access_owned_credential(workspace=WORKSPACE, body=locator)

    service_config.openshell_legacy_credentials.append(
        OpenShellLegacyCredential(name=legacy_name, entity_id=source.id, storage_name=locator.storage_name(WORKSPACE))
    )
    with pytest.raises(PermissionDeniedError):
        await client.access_owned_credential(
            workspace=WORKSPACE, body=locator.model_copy(update={"provider_id": "foreign"})
        )

    assert (await client.access_owned_credential(workspace=WORKSPACE, body=locator)).data().value == CREDENTIAL
    old_release = await legacy.access_secret(workspace=WORKSPACE, name=legacy_name)
    assert old_release.data().value == CREDENTIAL.get_secret_value()
    await client.delete_owned_credential(workspace=WORKSPACE, body=locator)
    with pytest.raises(NotFoundError):
        await legacy.access_secret(workspace=WORKSPACE, name=legacy_name)

    removed = (await legacy.create_secret(workspace=WORKSPACE, body=body)).data()
    assert removed.id != source.id
    with pytest.raises(PermissionDeniedError):
        await client.access_owned_credential(workspace=WORKSPACE, body=locator)
    with pytest.raises(PermissionDeniedError):
        await client.delete_owned_credential(workspace=WORKSPACE, body=locator)
    assert (await legacy.get_secret(workspace=WORKSPACE, name=legacy_name)).data().id == removed.id


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_mode", ["trusted-headers", "workload-token"])
@pytest.mark.parametrize("workload_kind", ["job", "deployment"])
async def test_bound_secret_carries_creator_after_verifying_workload(
    transport_mode: Literal["trusted-headers", "workload-token"],
    workload_kind: Literal["job", "deployment"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key_file = tmp_path / "registration.key"
    key_file.write_bytes(KEY)
    service_config = SecretsServiceConfig(openshell_registration_key_files={"gateway": key_file})
    monkeypatch.setattr(openshell_bindings, "get_service_config", lambda _: service_config)

    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signing_file = tmp_path / "synthetic-platform-signing.pem"
    signing_file.write_bytes(
        signing_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    workload_config = (
        OIDCWorkloadConfig(client_id="test-workload", token_private_key_file=str(signing_file))
        if transport_mode == "workload-token"
        else None
    )
    auth_config = AuthConfig(enabled=True, oidc=OIDCConfig(workload=workload_config))
    Configuration.set_override(auth_config)
    caller = Principal(id=DRIVER_PRINCIPAL)
    deployment_status = "READY"
    creator_allowed = True
    stored_secret_id = "selected-id"
    scoped_creator = False
    final_calls: list[Principal] = []
    app = FastAPI()
    app.include_router(openshell_bindings.router, prefix="/apis/secrets")

    spec = {
        "steps": [
            {
                "name": "run",
                "executor": {"provider": "subprocess", "command": ["true"]},
                "secret_refs": ["keys/selected"],
                "secret_ids": {"keys/selected": "selected-id"},
                "gateway_providers": {
                    "provider-alias": {"profile": "provider-profile", "credentials": {"API_KEY": "keys/selected"}}
                },
            }
        ]
    }

    class WorkloadEntities:
        async def get_by_id(self, entity_type: type, entity_id: str) -> openshell_bindings._JobAttemptRecord:
            assert entity_type is openshell_bindings._JobAttemptRecord
            assert entity_id == "attempt-id"
            attempt = openshell_bindings._JobAttemptRecord.model_validate(
                {
                    "name": "attempt",
                    "workspace": "apps",
                    "job": "job-id",
                    "status": "active",
                    "platform_spec": spec,
                }
            )
            attempt._auth_context = AuthContext(
                principal_id="workload:parent" if scoped_creator else CREATOR,
                principal_on_behalf_of=CREATOR if scoped_creator else None,
            )
            return attempt

    async def workload_api(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs/workload"):
            return httpx.Response(
                200,
                json={
                    "name": "workload",
                    "workspace": "apps",
                    "id": "job-id",
                    "attempt_id": "attempt-id",
                    "source": "test",
                    "fileset": "results",
                    "status": "error" if deployment_status == "FAILED" else "active",
                    "platform_spec": spec,
                    "created_by": CREATOR,
                },
            )
        if request.url.path.endswith("/jobs/job-id/steps/run"):
            return httpx.Response(
                200,
                json={
                    "name": "run",
                    "workspace": "apps",
                    "id": "step-id",
                    "entity_id": "step-id",
                    "attempt_id": "attempt-id",
                    "parent": "attempt-id",
                    "status": "active",
                },
            )
        if request.url.path.endswith("/deployments/workload"):
            return httpx.Response(
                200,
                json={
                    "name": "workload",
                    "workspace": "apps",
                    "id": "deployment-id",
                    "deployment_config": "deploy-config",
                    "status": deployment_status,
                    "created_by": CREATOR,
                    "auth_context": {
                        "principal_id": "workload:parent" if scoped_creator else CREATOR,
                        "principal_on_behalf_of": CREATOR if scoped_creator else None,
                    },
                },
            )
        assert request.url.path.endswith("/deployment-configs/deploy-config")
        return httpx.Response(
            200,
            json={
                "workspace": "apps",
                "gateway_providers": {
                    "provider-alias": {"profile": "provider-profile", "credentials": {"API_KEY": "keys/selected"}}
                },
            },
        )

    async def final_read(request: httpx.Request) -> httpx.Response:
        if transport_mode == "workload-token":
            assert "x-nhx-principal-id" not in request.headers
            resolved = await resolve_workload_access_token(
                auth_config, request.headers["authorization"].removeprefix("Bearer ")
            )
            assert resolved is not None
            principal = resolved.principal
        else:
            assert "authorization" not in request.headers
            principal = Principal.from_headers(dict(request.headers))
            assert principal is not None
        assert principal.id == DRIVER_PRINCIPAL
        assert principal.on_behalf_of == CREATOR
        if request.url.path.endswith("/access"):
            final_calls.append(principal)
        assert request.url.path in (
            "/apis/secrets/v2/workspaces/keys/secrets/selected",
            "/apis/secrets/v2/workspaces/keys/secrets/selected/access",
        )
        if not creator_allowed:
            return httpx.Response(403, json={"detail": "Forbidden"})
        return httpx.Response(
            200,
            json={
                "id": stored_secret_id,
                "workspace": "keys",
                "name": "selected",
                "value": CREDENTIAL.get_secret_value(),
            },
        )

    def delegated_client(*, as_service: str, on_behalf_of: Principal, internal: bool, retry: object) -> AsyncNemoClient:
        return get_async_nemo_client(
            as_service=as_service,
            on_behalf_of=on_behalf_of,
            internal=internal,
            base_url=ORIGIN,
            http_client=outbound,
        )

    def digest(values: list[str | None]) -> str:
        return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:63]

    if workload_kind == "job":
        workload = GatewayWorkload(
            kind="job", workspace="apps", name="workload", id="step-id", attempt_id="attempt-id", step_name="run"
        )
        sandbox_scope = "apps/workload/attempt-id/run"
    else:
        workload = GatewayWorkload(kind="deployment", workspace="apps", name="workload", id="deployment-id")
        sandbox_scope = "apps/workload"
    sandbox = "nhx-" + hashlib.sha256(sandbox_scope.encode()).hexdigest()[:14]
    owner = digest(["gateway", "apps", sandbox])
    provider = "nhx-" + digest([owner, "provider-alias", workload.id, workload.attempt_id])[:40]
    tickets = RegistrationTickets(KEY, "gateway")
    scope = BindingScope(
        gateway_id="gateway",
        gateway_workspace="gateway-ws",
        provider=provider,
        credential_key="API_KEY",
        secret_workspace="keys",
        secret_name="selected",
        job_id=sandbox,
        principal_id=CREATOR,
        workload=workload,
    )
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(final_read)) as outbound,
            httpx.AsyncClient(transport=httpx.MockTransport(workload_api)) as platform_http,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as api,
        ):
            app.dependency_overrides[get_auth_client] = lambda: AuthClient(config=auth_config, principal=caller)
            app.dependency_overrides[get_nemo_client] = lambda: AsyncNemoClient(
                base_url=ORIGIN, http_client=platform_http
            )
            app.dependency_overrides[get_entity_client] = WorkloadEntities
            monkeypatch.setattr(openshell_bindings, "get_async_nemo_client", delegated_client)
            client = AsyncOpenShellSecretsClient(base_url=ORIGIN, http_client=api)
            request = OpenShellBindingRead(gateway="gateway", ticket=tickets.sign(scope))
            assert (await client.access_bound_secret(body=request)).data().value == CREDENTIAL.get_secret_value()
            assert len(final_calls) == 1

            for invalid in (
                tickets.sign(scope.model_copy(update={"principal_id": "foreign"})),
                tickets.sign(scope.model_copy(update={"secret_name": "foreign"})),
                tickets.sign(scope.model_copy(update={"workload": None})),
                SecretStr("forged-ticket"),
            ):
                with pytest.raises(PermissionDeniedError) as denied:
                    await client.access_bound_secret(body=request.model_copy(update={"ticket": invalid}))
                assert CREDENTIAL.get_secret_value() not in denied.value.detail
            caller = Principal(id="service:unrelated")
            with pytest.raises(PermissionDeniedError):
                await client.access_bound_secret(body=request)
            caller = Principal(id=DRIVER_PRINCIPAL)
            deployment_status = "LOST"
            scoped_creator = True
            with pytest.raises(PermissionDeniedError):
                await client.access_bound_secret(body=request)
            deployment_status = "FAILED"
            scoped_creator = False
            with pytest.raises(PermissionDeniedError):
                await client.access_bound_secret(body=request)
            assert len(final_calls) == 1

            deployment_status = "READY"
            if workload_kind == "job":
                stored_secret_id = "recreated-id"
                with pytest.raises(PermissionDeniedError):
                    await client.access_bound_secret(body=request)
                assert len(final_calls) == 1
                stored_secret_id = "selected-id"
            creator_allowed = False
            with pytest.raises(PermissionDeniedError):
                await client.access_bound_secret(body=request)
            assert len(final_calls) == (1 if workload_kind == "job" else 2)
    finally:
        Configuration.clear_override(AuthConfig)


@pytest.fixture
def authorized_owned_context(service_config: SecretsServiceConfig) -> Iterator[ClientContext]:
    auth = AuthServiceConfig(
        enabled=True,
        policy_decision_point_base_url=ORIGIN,
        allowed_service_principals=[DRIVER_PRINCIPAL.removeprefix("service:"), "other"],
    )
    with create_test_client(
        SecretsService,
        auth_enabled=True,
        service_configs={SecretsService: service_config, AuthServiceConfig: auth},
        client_type=ClientContext,
        workspaces=[WORKSPACE],
        projects=[],
    ) as context:
        yield context


@pytest.mark.asyncio
@pytest.mark.integration
async def test_embedded_policy_admits_only_the_driver_to_owned_storage(
    authorized_owned_context: ClientContext,
) -> None:
    locator = _locator()
    create = OwnedCredentialCreate.model_validate({**locator.model_dump(exclude={"legacy_name"}), "value": CREDENTIAL})
    client = AsyncOpenShellSecretsClient.from_client(authorized_owned_context.async_client)
    driver = client.with_headers({"X-NHX-Principal-Id": DRIVER_PRINCIPAL})
    other = client.with_headers({"X-NHX-Principal-Id": "service:other"})
    delegated = driver.with_headers({"X-NHX-Principal-On-Behalf-Of": CREATOR})
    with pytest.raises(PermissionDeniedError):
        await other.create_owned_credential(workspace=WORKSPACE, body=create)
    await driver.create_owned_credential(workspace=WORKSPACE, body=create)
    for caller in (other, delegated):
        with pytest.raises(PermissionDeniedError) as denied:
            await caller.access_owned_credential(workspace=WORKSPACE, body=locator)
        assert CREDENTIAL.get_secret_value() not in denied.value.detail
    assert (await driver.access_owned_credential(workspace=WORKSPACE, body=locator)).data().value == CREDENTIAL
    with pytest.raises(PermissionDeniedError):
        await other.delete_owned_credential(workspace=WORKSPACE, body=locator)
    await driver.delete_owned_credential(workspace=WORKSPACE, body=locator)
