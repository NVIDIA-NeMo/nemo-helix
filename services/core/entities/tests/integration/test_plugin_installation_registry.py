# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the registry through the typed client, Entities HTTP API and migrated SQLite database."""

from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.deployable_plugins.manifest import parse_manifest, review_manifest
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.entity_client import NemoEntitiesClient, NemoEntityConflictError, NemoEntityNotFoundError
from nhx.common.auth import get_auth_client
from nhx.common.auth.client import AuthClient
from nhx.common.auth.models import Principal
from nhx.common.auth.token_claims import TokenClaims
from nhx.common.auth.token_resolver import ResolvedBearerToken, ResolvedTokenKind
from nhx.common.config import AuthConfig
from nhx.common.entities.constants import PLUGIN_INSTALLATION_ENTITY_TYPE
from nhx.core.entities.api.server import app
from nhx.platform_runner.deployable_plugins.registry import ConsentMismatch, InstallationRegistry

pytestmark = pytest.mark.asyncio

DOCUMENT = b"""schema_version: 3
plugin:
  name: phoenix
  title: Phoenix
  components:
    api:
      port: 6007
      health: /health
      source: {image: 'example/phoenix@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'}
      env: [{name: MODE, value: private-literal}]
"""


async def test_private_installation_lifecycle(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    (await client.post("/apis/entities/v2/workspaces", json={"name": "system"})).raise_for_status()
    principal = Principal(id="service:plugins")
    token = ResolvedBearerToken(
        token_kind=ResolvedTokenKind.WORKLOAD_ACCESS_TOKEN,
        claims=TokenClaims(
            subject=principal.id, email=None, groups=[], scopes=["platform:read", "platform:write"], raw_claims={}
        ),
    )
    auth = AuthClient(config=AuthConfig(enabled=True), principal=principal, resolved_bearer_token=token)
    monkeypatch.setitem(app.dependency_overrides, get_auth_client, lambda: auth)
    # Ordinary Entities permissions alone must never reveal an installation snapshot.
    monkeypatch.setattr(AuthClient, "check_permissions", AsyncMock(return_value=True))
    preview, digest = review_manifest(parse_manifest(DOCUMENT))
    async with AsyncNemoClient(base_url="http://test", http_client=client) as platform_client:
        entities = NemoEntitiesClient(AsyncEntitiesClient.from_client(platform_client))
        registry = InstallationRegistry(entities)
        ui = DOCUMENT + b"  navigation: [{label: Phoenix, path: /phoenix}]\n"
        with pytest.raises(ValueError, match="UI"):
            await registry.register(ui, approved_sha256=review_manifest(parse_manifest(ui))[1], approved_by="reviewer")
        with pytest.raises(ConsentMismatch):
            await registry.register(
                DOCUMENT.replace(b"private-literal", b"changed"), approved_sha256=digest, approved_by="reviewer"
            )
        result = await registry.register(DOCUMENT, approved_sha256=digest, approved_by="reviewer")
        assert result.manifest == preview and result.manifest_sha256 == digest and result.enabled
        assert "MODE" in result.model_dump_json() and "private-literal" not in result.model_dump_json()
        with pytest.raises(NemoEntityConflictError):
            await registry.register(DOCUMENT, approved_sha256=digest, approved_by="reviewer")

        registry = InstallationRegistry(entities)  # read persisted state, not an in-process cache
        assert await registry.get("phoenix") == result
        disabled = await registry.set_enabled("phoenix", False, result.revision)
        assert not disabled.enabled
        with pytest.raises(ConsentMismatch):
            await registry.set_enabled("phoenix", True, result.revision)
        result = await registry.set_enabled("phoenix", True, disabled.revision)
        assert result.enabled
        path = f"/apis/entities/v2/workspaces/system/entities/{PLUGIN_INSTALLATION_ENTITY_TYPE}"
        raw = (await client.get(path + "/phoenix")).raise_for_status().json()
        assert raw["data"]["approved_by"] == "reviewer" and "private-literal" in str(raw["data"]["snapshot"])
        assert raw["db_version"] > 1
        stale = await client.delete(path + "/phoenix", params={"expected_db_version": raw["db_version"] - 1})
        assert stale.status_code == 409
        assert await registry.get("phoenix") == result
        assert (await client.get(path.replace("/system/", "/-/"))).status_code == 403
        auth.resolved_bearer_token = None
        for url in (path, path + "/phoenix", f"/apis/entities/v2/entities/{raw['id']}"):
            response = await client.get(url)
            assert response.status_code == 403 and "private-literal" not in response.text
        assert (await client.delete(path + "/phoenix")).status_code == 403
        auth.resolved_bearer_token = token
        await registry.remove("phoenix", result.revision)
        with pytest.raises(NemoEntityNotFoundError):
            await registry.get("phoenix")
        replacement = await registry.register(DOCUMENT, approved_sha256=digest, approved_by="reviewer")
        with pytest.raises(ConsentMismatch):
            await registry.remove("phoenix", result.revision)
        assert await registry.get("phoenix") == replacement
