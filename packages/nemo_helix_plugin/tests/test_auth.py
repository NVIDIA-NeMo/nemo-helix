# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from unittest.mock import patch

import nhx.common.auth as nhx_common_auth
import pytest
from nemo_helix_plugin.auth import AuthContext, is_service_principal_id
from nemo_helix_plugin.auth.workload_identity import (
    DEFAULT_WORKLOAD_AUDIENCE,
    WorkloadIdentityConfigError,
    get_workload_delegation_audience,
    get_workload_token_issuer,
    is_workload_identity_token_exchange_enabled,
)
from nhx.common.auth import AuthClient, AuthConfig, Principal, auth_client_context


def test_auth_context_from_runtime_or_headers_uses_platform_runtime_context() -> None:
    token = auth_client_context.set(
        AuthClient(
            principal=Principal(
                id="bearer@example.com",
                account_id="account-bearer",
                email="bearer@example.com",
                groups=["runtime"],
                authz_aliases=["bearer@example.com"],
            ),
            config=AuthConfig(),
        )
    )
    try:
        auth_context = AuthContext.from_runtime_or_headers({"X-NHX-Principal-Id": "user:header"})
    finally:
        auth_client_context.reset(token)

    assert auth_context is not None
    assert auth_context.principal_id == "bearer@example.com"
    assert auth_context.principal_account_id == "account-bearer"
    assert auth_context.principal_email == "bearer@example.com"
    assert auth_context.principal_groups == ["runtime"]
    assert auth_context.principal_authz_aliases == ["bearer@example.com"]


def test_auth_context_from_headers_preserves_account_alias_context() -> None:
    auth_context = AuthContext.from_headers(
        {
            "X-NHX-Principal-Id": "service:worker",
            "X-NHX-Actor-Account-Id": "account-worker",
            "X-NHX-Actor-Aliases": "service:worker,legacy-worker",
            "X-NHX-Principal-On-Behalf-Of": "user@example.com",
            "X-NHX-Subject-Account-Id": "account-user",
            "X-NHX-Subject-Aliases": "legacy-user,user@example.com",
        }
    )

    assert auth_context is not None
    assert auth_context.principal_account_id == "account-worker"
    assert auth_context.principal_authz_aliases == ["service:worker", "legacy-worker"]
    assert auth_context.principal_on_behalf_of_account_id == "account-user"
    assert auth_context.principal_on_behalf_of_authz_aliases == ["legacy-user", "user@example.com"]

    principal = auth_context.to_principal()
    assert principal.account_id == "account-worker"
    assert principal.authz_aliases == ["service:worker", "legacy-worker"]
    assert principal.on_behalf_of_account_id == "account-user"
    assert principal.on_behalf_of_authz_aliases == ["legacy-user", "user@example.com"]


def test_auth_context_from_runtime_or_headers_ignores_raw_headers() -> None:
    token = auth_client_context.set(None)
    try:
        auth_context = AuthContext.from_runtime_or_headers(
            {
                "X-NHX-Principal-Id": "user:alice",
                "X-NHX-Principal-Email": "alice@example.com",
                "X-NHX-Principal-Groups": "research,platform",
            }
        )
    finally:
        auth_client_context.reset(token)

    assert auth_context is None


def test_get_workload_delegation_audience_warns_and_defaults_on_config_error(caplog: pytest.LogCaptureFixture) -> None:
    with (
        patch("nhx.common.config.get_auth_config", side_effect=RuntimeError("invalid config")),
        caplog.at_level(logging.WARNING, logger="nemo_helix_plugin.auth.workload_identity"),
    ):
        audience = get_workload_delegation_audience()

    assert audience == DEFAULT_WORKLOAD_AUDIENCE
    assert "Could not resolve auth config for workload delegation audience" in caplog.text


def test_workload_token_issuer_matches_the_tokens_this_helix_signs() -> None:
    config = AuthConfig.model_validate({"token_signing": {"issuer": "https://helix.example/apis/auth"}})
    with patch("nhx.common.config.get_auth_config", return_value=config):
        assert get_workload_token_issuer() == "https://helix.example/apis/auth"
    with patch("nhx.common.config.get_auth_config", side_effect=RuntimeError("invalid config")):
        with pytest.raises(WorkloadIdentityConfigError, match="workload token issuer"):
            get_workload_token_issuer()


def test_workload_identity_token_exchange_enabled_raises_distinct_config_error() -> None:
    with patch("nhx.common.config.get_auth_config", side_effect=RuntimeError("invalid config")):
        with pytest.raises(WorkloadIdentityConfigError, match="Could not resolve auth config"):
            is_workload_identity_token_exchange_enabled()


@pytest.mark.parametrize(
    ("principal_id", "expected"),
    [
        ("service:deployments", True),
        (" service:jobs-controller ", True),
        ("user@example.com", False),
        ("service:", False),
        ("service:has spaces", False),
        ("service:/path", False),
        ("service:*", False),
        ("service:-starts-with-punctuation", False),
        ("service-account:deployments", False),
    ],
)
def test_service_principal_id_fallback_without_nhx_common(
    monkeypatch: pytest.MonkeyPatch, principal_id: str, expected: bool
) -> None:
    # Without nhx_common the shared service-principal parser can't be imported.
    monkeypatch.delattr(nhx_common_auth, "is_service_principal")

    assert is_service_principal_id(principal_id) is expected
