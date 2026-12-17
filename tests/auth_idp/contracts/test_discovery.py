# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import os
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from nemo_helix_ext.auth.helpers import select_advertised_client
from nemo_helix_ext.client.tls import HttpxTLSConfig

from tests.auth_idp.common import discover_runtime_nhx_config, require_capability, runtime_tls_config
from tests.auth_idp.device_flow import url_origin

pytestmark = [
    pytest.mark.auth_idp,
    pytest.mark.auth_idp_runtime,
    pytest.mark.e2e,
    pytest.mark.xdist_group("idp-live"),
]


def test_provider_gateway_serves_oidc_discovery(auth_idp_case, auth_idp_runtime):
    require_capability(auth_idp_case, "gateway_discovery")

    tls_config = runtime_tls_config(auth_idp_runtime)
    response = httpx.get(auth_idp_runtime.discovery_url, timeout=10.0, **tls_config)

    response.raise_for_status()
    discovery = response.json()
    expected_issuer_path = urlparse(auth_idp_case.provider.issuer_url).path.rstrip("/")
    actual_issuer = urlparse(discovery["issuer"])
    assert actual_issuer.scheme == "https"
    assert actual_issuer.netloc
    if expected_issuer_path:
        assert actual_issuer.path.rstrip("/") == expected_issuer_path
    else:
        assert actual_issuer.path.rstrip("/") == ""
    assert discovery["jwks_uri"]
    assert url_origin(discovery["jwks_uri"]) == url_origin(discovery["issuer"])


def test_provider_discovery_exposes_device_flow_when_supported(auth_idp_case, auth_idp_runtime):
    require_capability(auth_idp_case, "device_flow")

    oidc = discover_runtime_nhx_config(auth_idp_runtime)
    public_client = select_advertised_client(oidc, "public")

    assert oidc.auth_enabled is True
    assert public_client.token_endpoint
    assert public_client.device_authorization_endpoint
    assert public_client.default_scopes


def test_provider_device_authorization_endpoint_issues_user_code(auth_idp_case, auth_idp_runtime):
    require_capability(auth_idp_case, "device_flow")

    oidc = discover_runtime_nhx_config(auth_idp_runtime)
    public_client = select_advertised_client(oidc, "public")
    tls_config = runtime_tls_config(auth_idp_runtime)
    assert public_client.device_authorization_endpoint is not None
    response = httpx.post(
        public_client.device_authorization_endpoint,
        data={
            "client_id": public_client.client_id,
            "scope": public_client.default_scopes,
        },
        timeout=30.0,
        **tls_config,
    )

    response.raise_for_status()
    body = response.json()
    assert body["device_code"]
    assert body["user_code"]
    assert url_origin(body["verification_uri"]) in {
        url_origin(public_client.device_authorization_endpoint),
    }

    verification_complete = urlparse(body["verification_uri_complete"])
    verification_uri = urlparse(body["verification_uri"])
    assert verification_complete.scheme == verification_uri.scheme
    assert verification_complete.netloc == verification_uri.netloc
    assert verification_complete.path == verification_uri.path
    verification_query = parse_qs(verification_complete.query)
    assert verification_query.get("code", verification_query.get("user_code")) == [body["user_code"]]


def test_provider_device_flow_authenticates_and_refreshes(auth_idp_case, auth_idp_runtime):
    require_capability(auth_idp_case, "device_flow")

    oidc = discover_runtime_nhx_config(auth_idp_runtime)
    public_client = select_advertised_client(oidc, "public")
    assert public_client.token_endpoint
    assert public_client.device_authorization_endpoint
    assert "offline_access" in public_client.default_scopes.split()
    token_source = public_client.bearer_token_source
    if os.environ.get("NHX_AUTHENTIK_COMPOSE_ID_TOKEN") == "1":
        assert token_source == "id_token"

    tls_config = runtime_tls_config(auth_idp_runtime)
    token_response = auth_idp_runtime.authenticate_device_flow(
        device_authorization_endpoint=public_client.device_authorization_endpoint,
        token_endpoint=public_client.token_endpoint,
        client_id=public_client.client_id,
        scope=public_client.default_scopes,
        username=auth_idp_case.provider.interactive_user_username,
        password=auth_idp_case.provider.interactive_user_password,
        tls_config=tls_config,
    )

    bearer = token_response[token_source]
    assert isinstance(bearer, str) and bearer
    refresh_token = token_response.get("refresh_token")
    assert isinstance(refresh_token, str)
    assert refresh_token

    authenticate_url = f"{auth_idp_runtime.gateway_base_url}/apis/auth/authenticate"
    if token_source == "id_token":
        _assert_id_token_authenticates(
            authenticate_url, bearer, auth_idp_case.provider.interactive_user_expected_email, tls_config
        )

    refresh_response = httpx.post(
        public_client.token_endpoint,
        data={
            "grant_type": "refresh_token",
            "client_id": public_client.client_id,
            "refresh_token": refresh_token,
            "scope": public_client.default_scopes,
        },
        timeout=30.0,
        **tls_config,
    )
    refresh_response.raise_for_status()
    refreshed = refresh_response.json()
    refreshed_bearer = refreshed[token_source]
    assert isinstance(refreshed_bearer, str) and refreshed_bearer
    if token_source == "id_token":
        assert refreshed_bearer != bearer
        _assert_id_token_authenticates(
            authenticate_url, refreshed_bearer, auth_idp_case.provider.interactive_user_expected_email, tls_config
        )


def _assert_id_token_authenticates(url: str, token: str, expected_email: str, tls_config: HttpxTLSConfig) -> None:
    response = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=10.0, **tls_config)
    assert response.status_code == 200, response.text
    authenticated = response.json()
    assert authenticated["email"] == expected_email
    assert authenticated["scopes"] == []
