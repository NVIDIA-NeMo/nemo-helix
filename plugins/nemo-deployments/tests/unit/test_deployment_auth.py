# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from unittest.mock import patch

import pytest
from nemo_deployments_plugin.deployment_auth import plan_deployment_auth, resolve_deployment_auth_config
from nemo_deployments_plugin.entities import DeploymentConfig, WorkloadIdentitySpec
from nemo_helix_plugin.auth import AuthContext

_MOD = "nemo_deployments_plugin.deployment_auth"


def test_runtime_identity_ignores_legacy_auth_values() -> None:
    stored = {
        "workloadIdentity": {
            "enabled": True,
            "workloadKind": "forged",
            "workloadId": "demo/v3",
            "tokenAudience": "forged",
            "serviceAccountName": "forged",
        },
        "authProxySidecarIdentity": "forged",
        "explicitWorkloadIdentity": True,
    }
    config = DeploymentConfig.model_validate({"name": "cfg", "workspace": "default", "data": stored, **stored})
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=True),
    ):
        resolved = resolve_deployment_auth_config(config)

    assert config.workload_identity is None
    assert resolved.workload_identity is not None
    assert resolved.workload_identity.workload_kind is None
    assert resolved.workload_identity.workload_id is None
    assert resolved.workload_identity.token_audience is None
    assert resolved.workload_identity.service_account_name is None
    assert resolved.auth_proxy_sidecar_identity == "deployments"
    assert "workload_identity" not in resolved._get_data_fields()


def _auth_context() -> AuthContext:
    return AuthContext(principal_id="user:alice", principal_groups=["research"])


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("exchange", [False, True])
@pytest.mark.parametrize("identity_enabled", [None, False])
def test_platform_auth_controls_proxy_and_required_workload_identity(
    enabled: bool, exchange: bool, identity_enabled: bool | None
) -> None:
    config = DeploymentConfig(
        name="test",
        workspace="default",
        workload_identity=(
            WorkloadIdentitySpec(enabled=identity_enabled, workloadKind="custom", tokenExpirationSeconds=900)
            if identity_enabled is not None
            else None
        ),
    )
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=enabled),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=exchange),
    ):
        resolved = resolve_deployment_auth_config(config)
    assert resolved.auth_proxy_sidecar is enabled
    assert (resolved.workload_identity is not None and resolved.workload_identity.enabled) is (enabled and exchange)
    if enabled and exchange and identity_enabled is not None:
        assert resolved.workload_identity is not None
        assert resolved.workload_identity.workload_kind == "custom"
        assert resolved.workload_identity.token_expiration_seconds == 900
    assert config.auth_proxy_sidecar is False


def test_auth_off_omits_auth_proxy_but_preserves_workload_identity_request() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=False),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=True),
    ):
        plan = plan_deployment_auth(
            on_behalf_of="user:alice",
            auth_context=_auth_context(),
            workload_name="hello-dep",
            workload_label="Agent deployment",
        )

    assert plan.auth_proxy_base_url is None
    assert plan.auth_proxy_on_behalf_of is None
    assert plan.workload_identity_enabled is True
    assert plan.error is None


@pytest.mark.parametrize("on_behalf_of", [None, "user:alice"])
def test_trusted_header_auth_uses_creator_on_behalf_of(on_behalf_of: str | None) -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=False),
        patch(f"{_MOD}.auth_proxy_port", return_value=8090),
    ):
        plan = plan_deployment_auth(
            on_behalf_of=on_behalf_of,
            auth_context=_auth_context(),
            workload_name="hello-dep",
            workload_label="Agent deployment",
        )

    assert plan.auth_proxy_base_url == "http://127.0.0.1:8090"
    assert plan.auth_proxy_on_behalf_of == "user:alice"
    assert plan.workload_identity_enabled is False
    assert plan.error is None


@pytest.mark.parametrize("exchange", [False, True])
def test_auth_off_needs_no_creator_or_proxy(exchange: bool) -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=False),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=exchange),
    ):
        plan = plan_deployment_auth(
            on_behalf_of=None,
            auth_context=None,
            workload_name="hello-dep",
            workload_label="Agent deployment",
        )
    assert plan.error is None
    assert plan.auth_proxy_base_url is None
    assert plan.auth_proxy_on_behalf_of is None
    assert plan.workload_identity_enabled is False


@pytest.mark.parametrize("exchange", [False, True])
@pytest.mark.parametrize("auth_context", [None, AuthContext(principal_id="")])
def test_authenticated_planning_rejects_missing_creator_without_delegation(
    exchange: bool, auth_context: AuthContext | None
) -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=exchange),
    ):
        plan = plan_deployment_auth(
            on_behalf_of=None,
            auth_context=auth_context,
            workload_name="hello-dep",
            workload_label="Agent deployment",
        )
    assert plan.error is not None
    assert "creator auth context" in plan.error
    assert "Recreate the deployment under the intended creator" in plan.error
    assert plan.auth_proxy_base_url is None
    assert plan.workload_identity_enabled is False


def test_trusted_header_auth_rejects_mismatched_creator() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=False),
    ):
        plan = plan_deployment_auth(
            on_behalf_of="user:mallory",
            auth_context=_auth_context(),
            workload_name="hello-dep",
            workload_label="Agent deployment",
        )
    assert plan.error is not None
    assert "does not match its creator" in plan.error
    assert plan.auth_proxy_base_url is None


def test_trusted_header_auth_rejects_delegation_without_captured_creator() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=False),
    ):
        plan = plan_deployment_auth(
            on_behalf_of="user:alice",
            auth_context=None,
            workload_name="puller",
            workload_label="Model weight puller",
        )

    assert plan.error is not None
    assert "creator auth context" in plan.error


def test_token_exchange_requires_auth_context_when_platform_auth_is_on() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=True),
    ):
        plan = plan_deployment_auth(
            on_behalf_of="user:alice",
            auth_context=None,
            workload_name="hello-dep",
            workload_label="Agent deployment",
        )

    assert plan.error is not None
    assert "creator auth context" in plan.error
    assert plan.workload_identity_enabled is False


def test_token_exchange_uses_workload_identity_without_trusted_on_behalf_of() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=True),
        patch(f"{_MOD}.auth_proxy_port", return_value=8090),
    ):
        plan = plan_deployment_auth(
            on_behalf_of="user:alice",
            auth_context=_auth_context(),
            workload_name="hello-dep",
            workload_label="Agent deployment",
        )

    assert plan.auth_proxy_base_url == "http://127.0.0.1:8090"
    assert plan.auth_proxy_on_behalf_of is None
    assert plan.workload_identity_enabled is True
    assert plan.error is None
