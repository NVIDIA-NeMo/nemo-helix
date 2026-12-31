# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Driver bearer authentication and creator permission checks through real Auth/Secrets."""

# ruff: noqa: E402 -- Check the optional SDK before imports.

import hashlib
import json
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("openshell")

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_deployments_plugin.backends.openshell.credential_driver import wire
from nemo_deployments_plugin.backends.openshell.credential_driver.registry import BindingRegistry, ProviderOwner
from nemo_deployments_plugin.backends.openshell.credential_driver.service import CredentialDriver
from nemo_deployments_plugin.entities import Deployment, DeploymentConfig
from nemo_deployments_plugin.service import DeploymentsService
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient
from nemo_helix_plugin.openshell.registration import BindingScope, RegistrationDenied, RegistrationTickets
from nemo_helix_plugin.openshell.types import GatewayProviderBinding, GatewayWorkload
from nemo_helix_plugin.secrets.client import AsyncSecretsClient, SecretsClient
from nemo_helix_plugin.secrets.owned import DRIVER_PRINCIPAL
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nhx.common.auth import Principal
from nhx.common.auth.workload_tokens import issue_service_workload_access_token_async
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import get_auth_config
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig, TokenSigningConfig
from nhx.common.secrets.encryption import get_base64_encoded_random_bytes
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.secrets.api.v2.secrets import openshell_bindings
from nhx.core.secrets.config import SecretsServiceConfig
from nhx.core.secrets.service import SecretsService
from nhx.platform_runner.plugin_adapter import NemoServiceAdapter
from nhx.testing import TEST_ADMIN_EMAIL, ClientContext, create_test_client
from pydantic import SecretStr

REGISTRATION_KEY = b"synthetic-registration-key-32-bytes"


class _DeploymentsService(NemoServiceAdapter):
    def __init__(self) -> None:
        super().__init__(DeploymentsService())


@pytest.fixture
def authorized_platform(tmp_path: Path) -> Iterator[ClientContext]:
    registration_key = tmp_path / "registration.key"
    registration_key.write_bytes(REGISTRATION_KEY)
    encryption = SecretsServiceConfig(
        openshell_registration_key_files={"gateway": registration_key},
        encryption={
            "current_provider": "current",
            "providers": {"secret_key": {"current": {"value": get_base64_encoded_random_bytes(32)}}},
        },
    )
    auth_service = AuthServiceConfig(
        enabled=True,
        policy_decision_point_base_url="http://127.0.0.1",
        admin_email=TEST_ADMIN_EMAIL,
        allowed_service_principals=[DRIVER_PRINCIPAL.removeprefix("service:")],
        bundle_cache_seconds=3600,
        policy_data_refresh_interval=3600,
    )
    with create_test_client(
        SecretsService,
        _DeploymentsService,
        client_type=ClientContext,
        auth_enabled=True,
        workspaces=["default", "driver-team"],
        service_configs={SecretsService: encryption, AuthServiceConfig: auth_service},
        # Seeded grants stay fixed while this test enables bearer authentication.
        auth_bundle_cache_seconds=3600,
        auth_policy_data_refresh_interval=3600,
    ) as context:
        yield context


@pytest.mark.asyncio
async def test_service_bearer_requires_signed_creator_permission(
    tmp_path: Path, authorized_platform: ClientContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = authorized_platform
    admin = context.client.with_headers(Principal(id=TEST_ADMIN_EMAIL, email=TEST_ADMIN_EMAIL).get_headers())
    SecretsClient.from_client(admin).create_secret(
        workspace="driver-team", body=HelixSecretCreateRequest(name="bound-token", value=SecretStr("synthetic-secret"))
    )
    entities = NemoEntitiesClient(
        AsyncEntitiesClient.from_client(
            context.async_client.with_headers({"X-NHX-Principal-Id": "service:deployments"})
        )
    )
    await entities.create(
        DeploymentConfig(
            name="provider-config",
            workspace="driver-team",
            gateway_providers={
                "provider-alias": GatewayProviderBinding(profile="profile", credentials={"API_TOKEN": "bound-token"})
            },
        )
    )
    deployment = await entities.create(
        Deployment(
            name="sandbox-deploy",
            workspace="driver-team",
            deployment_config="provider-config",
            status="READY",
        ).with_auth_context(AuthContext(principal_id=TEST_ADMIN_EMAIL))
    )
    sandbox = "nhx-" + hashlib.sha256(b"driver-team/sandbox-deploy").hexdigest()[:14]

    def digest(values: list[str | None]) -> str:
        return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:63]

    sandbox_owner = digest(["gateway", "driver-team", sandbox])
    provider = "nhx-" + digest([sandbox_owner, "provider-alias", deployment.id, None])[:40]
    tickets = RegistrationTickets(REGISTRATION_KEY, "gateway")
    scope = BindingScope(
        gateway_id="gateway",
        gateway_workspace="gateway-team",
        provider=provider,
        credential_key="API_TOKEN",
        secret_workspace="driver-team",
        secret_name="bound-token",
        job_id=sandbox,
        principal_id=TEST_ADMIN_EMAIL,
        workload=GatewayWorkload(kind="deployment", workspace="driver-team", name=deployment.name, id=deployment.id),
    )
    ticket = tickets.sign(scope)
    registry = BindingRegistry(tmp_path / "bindings.db", tickets)
    owner = ProviderOwner(workspace="gateway-team", provider=provider, provider_id="uuid", credential_key="API_TOKEN")
    handle = registry.register(owner, ticket)
    # Issue a second signed binding while permission is available; the changed
    # creator has no current read grant when the driver resolves it.
    denied_scope = scope.model_copy(update={"principal_id": "user-without-permission"})
    denied_handle = registry.register(owner, tickets.sign(denied_scope))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file = tmp_path / "token-key.pem"
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    auth = get_auth_config()
    with (
        patch.object(auth, "token_signing", TokenSigningConfig(key_id="driver-test", private_key_file=str(key_file))),
        patch.object(
            auth,
            "oidc",
            OIDCConfig(
                enabled=True,
                issuer="https://idp.example.test",
                audience="driver-test-audience",
                workload=OIDCWorkloadConfig(client_id="driver-test"),
            ),
        ),
    ):
        token = await issue_service_workload_access_token_async(
            auth, service_name=DRIVER_PRINCIPAL.removeprefix("service:")
        )
        monkeypatch.setattr(
            openshell_bindings,
            "get_async_nemo_client",
            partial(
                get_async_nemo_client,
                base_url=str(context.test_client.base_url),
                http_client=context.async_client._http,
            ),
        )
        client = AsyncSecretsClient.from_client(context.async_client.with_headers({"Authorization": f"Bearer {token}"}))
        driver = CredentialDriver(registry, client)

        def request(identifier: str) -> dict[str, Any]:
            return {
                "credentials": [
                    {
                        **owner.model_dump(),
                        "request_id": "read",
                        "handle": {"driver": "nemo", "handle": identifier},
                    }
                ]
            }

        response = await driver._dispatch("ResolveCredentials", request(handle))
        assert wire.data(response)["credentials"][0]["value"] == "synthetic-secret"
        with patch("nhx.core.secrets.api.v2.secrets.endpoints.envelope_decrypt") as decrypt:
            with pytest.raises(RegistrationDenied, match="creator"):
                await driver._dispatch("ResolveCredentials", request(denied_handle))
            decrypt.assert_not_called()
