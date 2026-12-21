# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The OpenShell credential driver exchanges a workload proof at the real discovery and token routes."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from nemo_deployments_plugin.backends.openshell.credential_driver import wire
from nemo_deployments_plugin.backends.openshell.credential_driver.delegated_access import DelegatedAccessExchange
from nemo_deployments_plugin.backends.openshell.credential_driver.registry import BindingRegistry, ProviderOwner
from nemo_deployments_plugin.backends.openshell.credential_driver.service import CredentialDriver
from nemo_deployments_plugin.backends.openshell.credential_driver.tickets import (
    BindingScope,
    RegistrationDenied,
    RegistrationTickets,
)
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.openshell.types import GatewayWorkload
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.common.auth import Principal
from nhx.common.auth.workload_delegations import (
    SYSTEM_WORKSPACE,
    WorkloadDelegationEntity,
    create_opaque_docker_proof_token,
    docker_delegation_name,
)
from nhx.common.config import AuthConfig, Configuration
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig
from nhx.common.entities import EntityNotFoundError
from nhx.core.auth.api.v2 import workload_token_exchange as exchange
from nhx.core.auth.api.v2.discovery import endpoints as discovery

HELIX = "https://helix.example"
DELEGATION_NAME = docker_delegation_name(
    workload_workspace="helix-team", job_id="job-1", attempt_id="attempt-1", step_id="step-1"
)


def platform(request: httpx.Request) -> httpx.Response:
    """Answer the driver's live-workload check; a proof binding makes no other platform call."""
    assert "/apis/jobs/" in request.url.path
    if request.url.path.endswith("/steps/run"):
        return httpx.Response(
            200,
            json={
                "id": "step-1",
                "entity_id": "step-1",
                "parent": "attempt-1",
                "attempt_id": "attempt-1",
                "name": "run",
                "workspace": "helix-team",
                "status": "active",
            },
        )
    return httpx.Response(
        200,
        json={
            "id": "job-id",
            "attempt_id": "attempt-1",
            "name": "job-1",
            "workspace": "helix-team",
            "source": "test",
            "platform_spec": {"steps": [{"name": "run", "executor": {"provider": "subprocess", "command": ["true"]}}]},
            "fileset": "results",
            "status": "active",
        },
    )


def resolve_request(owner: ProviderOwner, handle: str) -> dict[str, Any]:
    return {"credentials": [{**owner.model_dump(), "handle": {"driver": "nemo", "handle": handle}, "request_id": "r"}]}


@pytest.mark.asyncio
async def test_driver_exchanges_a_workload_proof_for_the_creators_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file = tmp_path / "workload-token-private-key.pem"
    key_file.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    proof, proof_hash = create_opaque_docker_proof_token(DELEGATION_NAME)
    delegation = WorkloadDelegationEntity(
        name=DELEGATION_NAME,
        workspace=SYSTEM_WORKSPACE,
        workload_subject=DELEGATION_NAME,
        workload_audience="nemo-helix",
        workload_workspace="helix-team",
        job_id="job-1",
        attempt_id="attempt-1",
        step_id="step-1",
        auth_context=AuthContext.from_principal(Principal(id="creator@example.com", groups=["editors"])),
        opaque_subject_token_hash=proof_hash,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
    )
    delegation._id = "workload_delegation-test-id"
    stored = {DELEGATION_NAME: delegation}

    class Entities:
        async def get(self, entity_type: type, name: str, *, workspace: str) -> WorkloadDelegationEntity:
            try:
                return stored[name]
            except KeyError:
                raise EntityNotFoundError("not found") from None

    async def no_idp_discovery(issuer: str, cache_ttl: int) -> dict[str, object]:
        return {}

    app = FastAPI()
    app.dependency_overrides[exchange.get_entity_client] = Entities
    app.include_router(discovery.router, prefix="/apis/auth")
    app.include_router(exchange.router, prefix="/apis/auth")
    monkeypatch.setattr(discovery, "_fetch_idp_discovery", no_idp_discovery)
    Configuration.set_override(
        AuthConfig(
            enabled=True,
            oidc=OIDCConfig(
                enabled=True,
                audience="test-audience",
                issuer="https://idp.example.com/",
                workload=OIDCWorkloadConfig(
                    client_id="nemo-helix-workload",
                    audience="nemo-helix",
                    scope="openid email groups",
                    token_private_key_file=str(key_file),
                ),
            ),
        )
    )

    tickets = RegistrationTickets(b"test-only-registration-key-32-bytes", "gateway-a")
    registry = BindingRegistry(tmp_path / "bindings.db", tickets)

    def register(provider: str, workload_proof: str) -> tuple[ProviderOwner, str]:
        owner = ProviderOwner(
            workspace="openshell-team",
            provider=provider,
            provider_id=f"{provider}-uuid",
            credential_key="NHX_PLATFORM_ACCESS_TOKEN",
        )
        scope = BindingScope(
            gateway_id="gateway-a",
            gateway_workspace="openshell-team",
            provider=provider,
            credential_key="NHX_PLATFORM_ACCESS_TOKEN",
            workload_proof=workload_proof,
            job_id="job-1",
            principal_id="creator@example.com",
            workload=GatewayWorkload(
                kind="job", workspace="helix-team", name="job-1", id="step-1", attempt_id="attempt-1", step_name="run"
            ),
        )
        return owner, registry.register(owner, tickets.sign(scope))

    try:
        async with (
            AsyncSecretsClient(
                base_url=HELIX,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(platform)),
                owns_http_client=True,
            ) as secrets_client,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as auth_client,
        ):
            driver = CredentialDriver(
                registry, secrets_client, delegated_access=DelegatedAccessExchange(HELIX, auth_client)
            )
            owner, handle = register("job-platform", proof)

            response = wire.data(await driver._dispatch("ResolveCredentials", resolve_request(owner, handle)))
            credential = response["credentials"][0]

            claims = jwt.decode(
                credential["value"], private_key.public_key(), algorithms=["RS256"], audience="nemo-helix"
            )
            assert claims["sub"] == "creator@example.com"
            assert claims["groups"] == "editors"
            assert claims["act"]["sub"] == DELEGATION_NAME
            assert claims["nhx_service_attributes"] == {
                "auth": {"delegation_id": delegation.id},
                "jobs": {"workspace": "helix-team"},
            }
            # The gateway stops injecting the token before Helix stops accepting it.
            assert datetime.fromisoformat(credential["expiration_time"]).timestamp() <= claims["exp"] - 30
            assert proof not in json.dumps(response)

            # A proof Helix never stored cannot select the grant, even naming the same delegation.
            forged_proof, _unused_hash = create_opaque_docker_proof_token(DELEGATION_NAME)
            forged_owner, forged_handle = register("forged-platform", forged_proof)
            with pytest.raises(RegistrationDenied, match="delegation is not active"):
                await driver._dispatch("ResolveCredentials", resolve_request(forged_owner, forged_handle))

            # Deleting the grant ends exchange for the real proof.
            del stored[DELEGATION_NAME]
            with pytest.raises(RegistrationDenied, match="delegation is not active"):
                await driver._dispatch("ResolveCredentials", resolve_request(owner, handle))
    finally:
        Configuration.clear_overrides()
