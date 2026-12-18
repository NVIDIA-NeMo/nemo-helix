# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for auth discovery."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from nemo_helix_plugin.client.oidc import parse_nhx_config, select_advertised_client
from nemo_helix_plugin.config import Runtime
from nhx.common.auth.discovery import AuthDiscoveryResponse, PublicOidcAdvertisedClient
from nhx.common.config import AuthConfig, Configuration, HelixConfig
from nhx.common.config.base import (
    OIDCConfidentialClientConfig,
    OIDCConfidentialClientProfile,
    OIDCConfig,
    OIDCPublicClientConfig,
    OIDCPublicClientProfile,
    OIDCServerSessionsConfig,
    OIDCWorkloadConfig,
    TokenSigningConfig,
)
from nhx.core.auth.api.v2.discovery.endpoints import (
    _clear_idp_discovery_cache,
    _fetch_idp_discovery,
    get_auth_discovery,
)
from nhx.core.auth.oidc_broker.routes import _bound_broker_client, _broker_client, _broker_client_metadata


@pytest.fixture(autouse=True)
def _clear_state():
    _clear_idp_discovery_cache()
    Configuration.clear_overrides()
    yield
    _clear_idp_discovery_cache()
    Configuration.clear_overrides()


def _public_client(**overrides: object) -> OIDCPublicClientConfig:
    values: dict[str, object] = {
        "client_id": "test-public",
        "authorization_endpoint": "https://sso.example.com/authorize",
        "token_endpoint": "https://sso.example.com/token",
        "device_authorization_endpoint": "https://sso.example.com/device/code",
        "bearer_token_source": "access_token",
        "default_scopes": "openid email offline_access",
        "device_authorization_requires_device_id": True,
        "device_authorization_display_name": "NeMo Helix CLI",
        "device_token_request_includes_scope": False,
    }
    values.update(overrides)
    return OIDCPublicClientConfig.model_validate(values)


def _confidential_client(**overrides: object) -> OIDCConfidentialClientConfig:
    values: dict[str, object] = {
        "client_id": "test-confidential",
        "client_secret_env_var": "NHX_OIDC_CLIENT_SECRET",
        "login_redirect_uri": "https://127.0.0.1:18082/apis/auth/v2/login/callback",
        "authorization_endpoint": "https://sso.example.com/authorize",
        "token_endpoint": "https://idp.internal/token",
        "default_scopes": "openid email offline_access",
    }
    values.update(overrides)
    return OIDCConfidentialClientConfig.model_validate(values)


def _set_config(oidc: OIDCConfig, *, advertised_base_url: str | None = "https://127.0.0.1:18082") -> None:
    auth = AuthConfig(
        enabled=True,
        policy_decision_point_base_url="http://localhost:8181",
        token_signing=TokenSigningConfig(private_key_file="/var/run/secrets/nemo-helix/private.pem"),
        oidc=oidc,
    )
    platform = HelixConfig(
        runtime=Runtime.NONE,
        base_url="http://nemo-api:8080",
        advertised_base_url=advertised_base_url,
    )
    Configuration.set_overrides({AuthConfig: auth, HelixConfig: platform})


@pytest.mark.asyncio
async def test_discovery_advertises_self_contained_public_and_confidential_clients() -> None:
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=_public_client(),
            confidential_client=_confidential_client(),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        )
    )

    result = await get_auth_discovery()

    assert result.auth_enabled is True
    assert result.oidc is not None
    clients = {client.name: client.model_dump() for client in result.oidc.clients}
    assert clients["public"] == {
        "name": "public",
        "client_id": "test-public",
        "issuer": "https://sso.example.com",
        "client_authentication": "public",
        "default": True,
        "server_side_sessions": False,
        "default_scopes": "openid email offline_access",
        "bearer_token_source": "access_token",
        "scope_prefix": None,
        "authorization_endpoint": "https://sso.example.com/authorize",
        "token_endpoint": "https://sso.example.com/token",
        "device_authorization_endpoint": "https://sso.example.com/device/code",
        "device_authorization_requires_device_id": True,
        "device_authorization_display_name": "NeMo Helix CLI",
        "device_token_request_includes_scope": False,
        "authorization_start_endpoint": None,
        "broker_token_endpoint": None,
    }
    assert clients["confidential"] == {
        "name": "confidential",
        "client_id": "test-confidential",
        "issuer": "https://sso.example.com",
        "client_authentication": "client_secret_basic",
        "default": False,
        "default_scopes": "openid email offline_access",
        "bearer_token_source": "access_token",
        "scope_prefix": None,
        "authorization_start_endpoint": "https://127.0.0.1:18082/apis/auth/v2/authorize",
        "broker_token_endpoint": "https://127.0.0.1:18082/apis/auth/v2/token",
    }
    response_fields = result.oidc.model_dump().keys()
    assert "client_id" not in response_fields
    assert "client_authentication" not in response_fields
    assert "public_client_id" not in response_fields
    assert "token_authorization_url" not in response_fields
    serialized = result.model_dump_json()
    assert "NHX_OIDC_CLIENT_SECRET" not in serialized
    assert "NHX_AUTH_SESSION_ENCRYPTION_KEY" not in serialized
    assert "https://idp.internal/token" not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize(("server_side_sessions", "expected"), [(False, "id_token"), (True, "access_token")])
async def test_discovery_advertises_id_token_only_for_a_direct_public_client(
    server_side_sessions: bool, expected: str
) -> None:
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=_public_client(bearer_token_source="id_token", server_side_sessions=server_side_sessions),
            confidential_client=_confidential_client(bearer_token_source="id_token"),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        )
    )
    result = await get_auth_discovery()
    assert result.oidc is not None
    assert [(client.name, client.bearer_token_source) for client in result.oidc.clients] == [
        ("public", expected),
        ("confidential", "access_token"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("public", "confidential", "expected_name"),
    [
        (_public_client(), None, "public"),
        (None, _confidential_client(), "confidential"),
    ],
)
async def test_single_interactive_profile_is_default(
    public: OIDCPublicClientConfig | None,
    confidential: OIDCConfidentialClientConfig | None,
    expected_name: str,
) -> None:
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=public,
            confidential_client=confidential,
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        )
    )

    result = await get_auth_discovery()

    assert result.oidc is not None
    assert [(client.name, client.default) for client in result.oidc.clients] == [(expected_name, True)]
    if confidential is not None:
        selected = _broker_client("public", client_id=confidential.client_id, issuer=result.oidc.issuer)
        assert selected.client_alias == "confidential"


@pytest.mark.asyncio
async def test_public_endpoints_fall_back_to_provider_discovery() -> None:
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=_public_client(
                authorization_endpoint=None,
                token_endpoint=None,
                device_authorization_endpoint=None,
            ),
        )
    )
    discovery_doc = {
        "authorization_endpoint": "https://discovered.example/authorize",
        "token_endpoint": "https://discovered.example/token",
        "device_authorization_endpoint": "https://discovered.example/device",
        "userinfo_endpoint": "https://discovered.example/userinfo",
    }

    with patch("nhx.core.auth.api.v2.discovery.endpoints.AsyncClient") as mock_client_class:
        mock_client = AsyncMock()
        mock_response = MagicMock(is_success=True)
        mock_response.json.return_value = discovery_doc
        mock_client.get.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client_class.return_value = mock_client
        result = await get_auth_discovery()

    assert result.oidc is not None
    public = result.oidc.clients[0]
    assert isinstance(public, PublicOidcAdvertisedClient)
    assert public.authorization_endpoint == "https://discovered.example/authorize"
    assert public.token_endpoint == "https://discovered.example/token"
    assert public.device_authorization_endpoint == "https://discovered.example/device"
    assert result.oidc.userinfo_endpoint == "https://discovered.example/userinfo"


@pytest.mark.asyncio
@pytest.mark.parametrize("alternate_available", [True, False])
async def test_direct_profiles_use_discovery_for_their_own_issuer(alternate_available: bool) -> None:
    primary = "https://sso.example.com"
    alternate = f"{primary}/alternate"
    explicit_device_endpoint = "https://device.example.com/authorize"
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer=primary,
            additional_issuers=[alternate],
            public_client=OIDCPublicClientConfig(client_id="primary"),
            clients=[
                OIDCPublicClientProfile(type="public", client_id="alternate", issuers=[alternate]),
                OIDCPublicClientProfile(
                    type="public",
                    client_id="override",
                    issuers=[alternate],
                    device_authorization_endpoint=explicit_device_endpoint,
                ),
            ],
        )
    )

    def provider_discovery(url: str, *, timeout: float) -> httpx.Response:
        assert timeout == 5.0
        issuer = url.removesuffix("/.well-known/openid-configuration")
        assert issuer in (primary, alternate)
        if issuer == alternate and not alternate_available:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "authorization_endpoint": f"{issuer}/authorize",
                "token_endpoint": f"{issuer}/token",
                "device_authorization_endpoint": f"{issuer}/device",
                "userinfo_endpoint": f"{issuer}/userinfo",
            },
        )

    with patch("nhx.core.auth.api.v2.discovery.endpoints.AsyncClient") as mock_client_class:
        mock_client = AsyncMock()
        mock_client.get.side_effect = provider_discovery
        mock_client.__aenter__.return_value = mock_client
        mock_client_class.return_value = mock_client

        result = await get_auth_discovery()

    assert result.oidc is not None
    assert result.oidc.userinfo_endpoint == f"{primary}/userinfo"
    public, alternate_client, override = result.oidc.clients
    assert isinstance(public, PublicOidcAdvertisedClient)
    assert isinstance(alternate_client, PublicOidcAdvertisedClient)
    assert isinstance(override, PublicOidcAdvertisedClient)
    assert public.token_endpoint == f"{primary}/token"
    assert alternate_client.authorization_endpoint == (f"{alternate}/authorize" if alternate_available else None)
    assert alternate_client.token_endpoint == (f"{alternate}/token" if alternate_available else None)
    assert alternate_client.device_authorization_endpoint == (f"{alternate}/device" if alternate_available else None)
    assert override.device_authorization_endpoint == explicit_device_endpoint
    assert mock_client.get.call_count == 2


@pytest.mark.asyncio
async def test_brokered_public_client_advertises_helix_endpoints() -> None:
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=_public_client(server_side_sessions=True),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
        )
    )

    result = await get_auth_discovery()

    assert result.oidc is not None
    public = result.oidc.clients[0]
    assert isinstance(public, PublicOidcAdvertisedClient)
    assert public.server_side_sessions is True
    assert public.authorization_start_endpoint == "https://127.0.0.1:18082/apis/auth/v2/authorize?client=public"
    assert public.broker_token_endpoint == "https://127.0.0.1:18082/apis/auth/v2/token?client=public"
    assert public.authorization_endpoint is None
    assert public.token_endpoint is None
    assert public.device_authorization_endpoint is None


@pytest.mark.asyncio
async def test_workload_capability_is_sourced_from_workload_profile() -> None:
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            workload=OIDCWorkloadConfig(
                client_id="test-workload",
                audience="nemo-helix",
                scope="openid email groups",
            ),
        )
    )

    result = await get_auth_discovery()

    assert result.oidc is not None
    assert result.oidc.workload_token_exchange_enabled is True
    assert result.oidc.workload_client_id == "test-workload"
    assert result.oidc.workload_token_endpoint == "https://127.0.0.1:18082/apis/auth/token"
    assert result.oidc.workload_audience == "nemo-helix"
    assert result.oidc.workload_scope == "openid email groups"


@pytest.mark.parametrize("with_workload", [False, True])
@pytest.mark.parametrize("with_external_exchange", [False, True])
@pytest.mark.asyncio
async def test_discovery_advertises_external_exchange_independently(
    with_workload: bool, with_external_exchange: bool
) -> None:
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer="https://sso.example.com",
            public_client=_public_client(token_exchange=with_external_exchange),
            confidential_client=_confidential_client(),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="NHX_AUTH_SESSION_ENCRYPTION_KEY"),
            workload=OIDCWorkloadConfig(client_id="internal") if with_workload else None,
        )
    )

    result = await get_auth_discovery()
    assert result.oidc is not None
    (default_client,) = [client for client in result.oidc.clients if client.default]
    assert default_client.client_id == "test-public"
    assert result.oidc.token_exchange_client_id == ("test-public" if with_external_exchange else None)
    endpoint = "https://127.0.0.1:18082/apis/auth/token"
    assert result.oidc.token_exchange_endpoint == (endpoint if with_external_exchange else None)
    assert result.oidc.workload_token_exchange_enabled == with_workload
    assert result.oidc.workload_client_id == ("internal" if with_workload else None)


@pytest.mark.asyncio
async def test_auth_disabled_has_no_oidc_document() -> None:
    Configuration.set_override(AuthConfig(enabled=False, oidc=OIDCConfig(enabled=False)))

    assert await get_auth_discovery() == AuthDiscoveryResponse(auth_enabled=False, oidc=None)


class TestIdpDiscoveryCache:
    @pytest.mark.asyncio
    async def test_cache_hit_avoids_http_call(self) -> None:
        discovery_doc = {"token_endpoint": "https://sso.example.com/token"}
        with patch("nhx.core.auth.api.v2.discovery.endpoints.AsyncClient") as mock_client_class:
            mock_client = AsyncMock()
            mock_response = MagicMock(is_success=True)
            mock_response.json.return_value = discovery_doc
            mock_client.get.return_value = mock_response
            mock_client.__aenter__.return_value = mock_client
            mock_client.__aexit__.return_value = None
            mock_client_class.return_value = mock_client

            assert await _fetch_idp_discovery("https://sso.example.com", 300) == discovery_doc
            assert await _fetch_idp_discovery("https://sso.example.com", 300) == discovery_doc
            assert mock_client.get.call_count == 1

    @pytest.mark.asyncio
    async def test_fetch_failure_returns_only_the_same_issuers_stale_cache(self) -> None:
        primary = "https://sso.example.com"
        alternate = f"{primary}/alternate"
        primary_doc = {"token_endpoint": f"{primary}/token"}
        alternate_doc = {"token_endpoint": f"{alternate}/token"}

        with (
            patch("nhx.core.auth.api.v2.discovery.endpoints.monotonic", return_value=1000) as clock,
            patch("nhx.core.auth.api.v2.discovery.endpoints.AsyncClient") as mock_client_class,
        ):
            mock_client = AsyncMock()
            mock_client.get.side_effect = [
                httpx.Response(200, json=primary_doc),
                httpx.Response(200, json=alternate_doc),
            ]
            mock_client.__aenter__.return_value = mock_client
            mock_client_class.return_value = mock_client

            assert await _fetch_idp_discovery(primary, 300) == primary_doc
            assert await _fetch_idp_discovery(alternate, 300) == alternate_doc
            assert await _fetch_idp_discovery(primary, 300) == primary_doc
            assert mock_client.get.call_count == 2

            clock.return_value = 1600
            mock_client.get.side_effect = httpx.ConnectError("Connection refused")

            assert await _fetch_idp_discovery(alternate, 300) == alternate_doc
            assert await _fetch_idp_discovery(primary, 300) == primary_doc
            assert await _fetch_idp_discovery(f"{primary}/uncached", 300) == {}
            assert mock_client.get.call_count == 5


@pytest.mark.asyncio
async def test_all_oidc_clients_are_discovered_by_issuer_and_client_id() -> None:
    primary = "https://sso.example.com"
    alternate = f"{primary}/alternate"
    _set_config(
        OIDCConfig(
            enabled=True,
            audience="test-audience",
            issuer=primary,
            additional_issuers=[alternate],
            public_client=_public_client(),
            server_sessions=OIDCServerSessionsConfig(encryption_key_env_var="SESSION_KEY"),
            clients=[
                OIDCConfidentialClientProfile.model_validate(
                    {
                        **_confidential_client().model_dump(),
                        "client_id": "studio+web",
                        "type": "confidential",
                        "issuers": [issuer],
                    }
                )
                for issuer in (primary, alternate)
            ]
            + [
                OIDCPublicClientProfile(type="public", client_id="public", bearer_token_source="id_token"),
            ],
        )
    )
    with patch(
        "nhx.core.auth.api.v2.discovery.endpoints._fetch_idp_discovery", new_callable=AsyncMock, return_value={}
    ):
        response = await get_auth_discovery()
    assert response.oidc is not None
    assert "client_profiles" not in response.oidc.model_dump()
    profiles = {(client.issuer, client.client_id): client for client in response.oidc.clients}
    assert profiles[(primary, "test-public")].default
    assert profiles[(primary, "public")].bearer_token_source == "id_token"
    sdk_config = parse_nhx_config(response.model_dump(mode="json"))
    assert select_advertised_client(sdk_config, client_id="studio+web", issuer=alternate).issuer == alternate

    studio = profiles[(primary, "studio+web")]
    assert studio.broker_token_endpoint == (
        "https://127.0.0.1:18082/apis/auth/v2/token?client_id=studio%2Bweb&issuer=https%3A%2F%2Fsso.example.com"
    )
    assert "NHX_OIDC_CLIENT_SECRET" not in response.model_dump_json()
    with pytest.raises(HTTPException, match="matches multiple issuers"):
        _broker_client("confidential", client_id=studio.client_id)
    broker_profile = _broker_client("confidential", client_id=studio.client_id, issuer=alternate)
    assert broker_profile.issuer == alternate
    assert broker_profile.client_id == studio.client_id
    assert broker_profile.client_secret_env_var == "NHX_OIDC_CLIENT_SECRET"
    assert _bound_broker_client(_broker_client_metadata(broker_profile)) == broker_profile
