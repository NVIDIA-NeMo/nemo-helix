# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.entities.types import Entity
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.types import ModelProvider
from nhx.common.auth import AuthContext
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.config import AuthConfig
from nhx.common.provider_credentials import (
    ProviderCredentialAuthorization,
    ProviderCredentialError,
    record_provider_authorization,
    resolve_provider_api_key,
)

CREATED = datetime(2026, 1, 1, tzinfo=timezone.utc)
PROVIDER = ModelProvider(
    id="provider-id",
    name="provider",
    workspace="workspace",
    host_url="https://provider.example.test/v1",
    api_key_secret_name="key-a",
    created_at=CREATED,
    updated_at=CREATED,
)
CREATOR = AuthContext(principal_id="alice@example.test")


@dataclass
class TestPlatform:
    __test__ = False

    actor: str = "service:models"
    creator: AuthContext | None = field(default_factory=lambda: CREATOR)
    authorizer: AuthContext | None = field(default_factory=lambda: CREATOR)
    entity_workspace: str = "workspace"
    db_version: int = 1
    secret_id: str = "secret-id"
    value: str = "synthetic-key"
    secret_created: datetime = CREATED - timedelta(days=1)
    denied: bool = False
    accessed: list[tuple[str, str | None, str]] = field(default_factory=list)
    exposed_provider: ModelProvider = field(default_factory=lambda: PROVIDER)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        actor = request.headers["x-nhx-principal-id"]
        subject = request.headers.get("x-nhx-principal-on-behalf-of")

        if path == "/apis/models/v2/workspaces/workspace/providers/provider":
            return httpx.Response(200, json=self.exposed_provider.model_dump(mode="json"))
        if path == "/apis/entities/v2/workspaces/workspace/entities/model_provider/provider":
            assert actor == self.actor
            assert subject is None
            authorization = (
                ProviderCredentialAuthorization(
                    secret_name="key-a",
                    secret_id="secret-id",
                    host_url=PROVIDER.host_url,
                    authorizer=self.authorizer,
                )
                if self.authorizer is not None
                else None
            )
            context = record_provider_authorization(self.creator, authorization) if self.creator else None
            entity = Entity(
                id=PROVIDER.id,
                workspace=self.entity_workspace,
                name=PROVIDER.name,
                entity_type="model_provider",
                data={
                    "host_url": self.exposed_provider.host_url,
                    "api_key_secret_name": self.exposed_provider.api_key_secret_name,
                    "_auth_context": context.model_dump(mode="json") if context is not None else None,
                },
                created_by=CREATOR.principal_id,
                created_at=CREATED,
                updated_at=self.exposed_provider.updated_at,
                db_version=self.db_version,
            )
            return httpx.Response(200, json=entity.model_dump(mode="json"))

        assert path in (
            "/apis/secrets/v2/workspaces/workspace/secrets/key-a",
            "/apis/secrets/v2/workspaces/workspace/secrets/key-a/access",
        )
        assert actor == self.actor
        assert subject == (self.authorizer or CREATOR).principal_id
        if self.denied:
            return httpx.Response(403, json={"detail": "Forbidden"})
        secret = {"id": self.secret_id, "name": "key-a", "workspace": "workspace"}
        if path.endswith("/access"):
            self.accessed.append((actor, subject, path))
            return httpx.Response(200, json=secret | {"value": self.value})
        return httpx.Response(200, json=secret | {"created_at": self.secret_created.isoformat()})


@pytest.fixture
def enabled_auth():
    config = AuthConfig(enabled=True)
    with (
        patch("nhx.common.provider_credentials.get_auth_config", return_value=config),
        patch("nhx.common.platform_client_context.get_auth_config", return_value=config),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["models", "inference-gateway"])
@pytest.mark.parametrize(
    "subject",
    [
        CREATOR,
        AuthContext(principal_id="service-account:customer-app"),
    ],
    ids=["user", "customer-service-account"],
)
async def test_provider_reads_as_service_representing_verified_authorizer(enabled_auth, service, subject):
    platform = TestPlatform(actor=f"service:{service}", authorizer=subject)
    async with httpx.AsyncClient(transport=httpx.MockTransport(platform.handle)) as http_client:
        client = get_async_nemo_client(
            base_url="http://platform.test", as_service=service, internal=True, http_client=http_client
        )
        models_client = AsyncModelsClient.from_client(client)
        provider = (await models_client.get_provider(workspace=PROVIDER.workspace, name=PROVIDER.name)).data()
        assert provider.id == PROVIDER.id
        assert provider.created_at == CREATED
        assert provider.updated_at == CREATED
        assert await resolve_provider_api_key(provider, client, service=service) == "synthetic-key"
        platform.value = "synthetic-rotated"
        assert await resolve_provider_api_key(provider, client, service=service) == "synthetic-rotated"
        platform.denied = True
        with pytest.raises(PermissionDeniedError):
            await resolve_provider_api_key(provider, client, service=service)

    assert (
        platform.accessed
        == [(f"service:{service}", subject.principal_id, "/apis/secrets/v2/workspaces/workspace/secrets/key-a/access")]
        * 2
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform",
    [
        TestPlatform(creator=None, authorizer=None),
        TestPlatform(authorizer=AuthContext(principal_id="service:internal")),
        TestPlatform(
            authorizer=None,
            db_version=2,
            exposed_provider=PROVIDER.model_copy(update={"host_url": "https://changed.example.test"}),
        ),
        TestPlatform(
            authorizer=None,
            db_version=2,
            exposed_provider=PROVIDER.model_copy(update={"api_key_secret_name": "key-b"}),
        ),
        TestPlatform(exposed_provider=PROVIDER.model_copy(update={"host_url": "https://changed.example.test"})),
        TestPlatform(exposed_provider=PROVIDER.model_copy(update={"api_key_secret_name": "key-b"})),
        TestPlatform(authorizer=None, secret_created=CREATED + timedelta(days=1)),
    ],
    ids=[
        "missing-provenance",
        "internal-authorizer",
        "legacy-raw-host-update",
        "legacy-raw-key-update",
        "raw-host-update",
        "raw-key-update",
        "legacy-secret-recreated",
    ],
)
async def test_unverified_provider_binding_cannot_access_plaintext(enabled_auth, platform):
    async with httpx.AsyncClient(transport=httpx.MockTransport(platform.handle)) as http_client:
        client = get_async_nemo_client(
            base_url="http://platform.test", as_service="models", internal=True, http_client=http_client
        )
        with pytest.raises(ProviderCredentialError, match="Replace the model provider"):
            await resolve_provider_api_key(platform.exposed_provider, client, service="models")
    assert platform.accessed == []


@pytest.mark.asyncio
async def test_legacy_provider_can_reuse_a_corroborated_creation_record(enabled_auth):
    platform = TestPlatform(authorizer=None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(platform.handle)) as http_client:
        client = get_async_nemo_client(
            base_url="http://platform.test", as_service="models", internal=True, http_client=http_client
        )
        assert await resolve_provider_api_key(PROVIDER, client, service="models") == "synthetic-key"


@pytest.mark.asyncio
async def test_recreated_secret_requires_provider_reauthorization(enabled_auth):
    platform = TestPlatform(secret_id="replacement-id", value="synthetic-replacement")
    async with httpx.AsyncClient(transport=httpx.MockTransport(platform.handle)) as http_client:
        client = get_async_nemo_client(
            base_url="http://platform.test", as_service="models", internal=True, http_client=http_client
        )
        with pytest.raises(ProviderCredentialError, match="Replace the model provider"):
            await resolve_provider_api_key(PROVIDER, client, service="models")


@pytest.mark.asyncio
async def test_auth_disabled_provider_keeps_the_local_secret_lookup():
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        assert "x-nhx-principal-on-behalf-of" not in request.headers
        return httpx.Response(
            200, json={"id": "secret-id", "workspace": "workspace", "name": "key-a", "value": "synthetic-local-key"}
        )

    config = AuthConfig(enabled=False)
    with (
        patch("nhx.common.provider_credentials.get_auth_config", return_value=config),
        patch("nhx.common.platform_client_context.get_auth_config", return_value=config),
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
            client = get_async_nemo_client(
                base_url="http://platform.test", as_service="models", internal=True, http_client=http_client
            )
            assert await resolve_provider_api_key(PROVIDER, client, service="models") == "synthetic-local-key"
            no_key = PROVIDER.model_copy(update={"api_key_secret_name": None})
            assert await resolve_provider_api_key(no_key, client, service="models") is None

    assert requests == ["/apis/secrets/v2/workspaces/workspace/secrets/key-a/access"]
