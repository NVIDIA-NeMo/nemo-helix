# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for auth-proxy sidecar compilation in the deployments plugin."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from nemo_deployments_plugin.auth_proxy import AUTH_PROXY_CONTAINER_NAME, build_auth_proxy_container
from nemo_deployments_plugin.entities import Container, DeploymentConfig, EnvVar, WorkloadIdentitySpec
from nemo_helix_plugin.auth import AuthContext

_MOD = "nemo_deployments_plugin.auth_proxy"


@pytest.mark.parametrize("exchange", [False, True])
@pytest.mark.parametrize(
    "ca_envvar,supported",
    [("NHX_CLIENT_SSL_CERT_FILE", True), ("SSL_CERT_FILE", True), ("REQUESTS_CA_BUNDLE", False)],
)
def test_sidecar_shares_only_supported_workload_ca_paths_for_token_exchange(
    exchange: bool, ca_envvar: str, supported: bool
) -> None:
    config = _config(
        workload_identity=WorkloadIdentitySpec(enabled=exchange),
        containers=[
            Container(
                name="client",
                image="example.test/client:v2",
                env=[
                    EnvVar(name=ca_envvar, value="/custom/trust/roots.pem"),
                    EnvVar(name="API_KEY", value="private"),
                    EnvVar(name="NHX_BASE_URL", value="https://attacker.invalid"),
                    EnvVar(name="NHX_AUTH_PROXY_PRINCIPAL", value="admin"),
                ],
            )
        ],
    )
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}._upstream_base_url", return_value="https://gateway.example.test"),
    ):
        container = build_auth_proxy_container(config, auth_context=AuthContext(principal_id="user:alice"))
    assert container is not None
    env = {item.name: item.value for item in container.env}
    assert env.get(ca_envvar) == ("/custom/trust/roots.pem" if exchange and supported else None)
    assert "API_KEY" not in env
    assert env["NHX_BASE_URL"] == "https://gateway.example.test"
    assert env["NHX_AUTH_PROXY_PRINCIPAL"] == "deployments"


def _config(**kwargs) -> DeploymentConfig:
    return DeploymentConfig(name="dep", workspace="default", **kwargs)


@pytest.mark.parametrize("legacy_flag", [False, True])
def test_sidecar_is_automatic_when_auth_enabled(legacy_flag: bool) -> None:
    config = _config(auth_proxy_sidecar=legacy_flag)
    with patch(f"{_MOD}.platform_auth_enabled", return_value=True):
        container = build_auth_proxy_container(config, auth_context=AuthContext(principal_id="user:alice"))
    assert container is not None
    env = {item.name: item.value for item in container.env}
    assert env["NHX_AUTH_PROXY_PRINCIPAL"] == "deployments"
    assert env["NHX_AUTH_PROXY_ON_BEHALF_OF"] == "user:alice"


def test_no_sidecar_when_auth_disabled() -> None:
    # Requested but auth off -> no-op.
    with patch(f"{_MOD}.platform_auth_enabled", return_value=False):
        assert (
            build_auth_proxy_container(_config(auth_proxy_sidecar=True, auth_proxy_sidecar_identity="agents")) is None
        )


def test_builds_sidecar_when_requested_and_auth_on() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.get_qualified_image", return_value="my-registry/nhx-api:local"),
        patch(f"{_MOD}._upstream_base_url", return_value="http://nemo-helix-api:8080"),
    ):
        container = build_auth_proxy_container(
            _config(auth_proxy_sidecar=True, auth_proxy_sidecar_identity="agents"),
            auth_context=AuthContext(principal_id="user:alice"),
        )
    assert container is not None
    assert container.name == AUTH_PROXY_CONTAINER_NAME
    assert container.image == "my-registry/nhx-api:local"
    assert container.command == ["nemo", "services", "run", "--sidecars", "auth-proxy"]
    assert container.restart_policy == "Always"
    env = {e.name: e.value for e in container.env}
    assert env["NHX_AUTH_PROXY_PRINCIPAL"] == "agents"
    assert env["NHX_BASE_URL"] == "http://nemo-helix-api:8080"
    assert env["XDG_STATE_HOME"] == "/tmp"
    assert env["NHX_DATA_DIR"] == "/tmp/nhx-data"
    # Loopback exec probe (proxy binds 127.0.0.1, so pod-IP httpGet would be refused).
    assert container.readiness_probe is not None
    assert container.readiness_probe.exec_action is not None
    assert "127.0.0.1" in " ".join(container.readiness_probe.exec_action.command)


@pytest.mark.parametrize(
    "creator,exchange,upstream,ok",
    [
        ("service:plugins", True, "https://helix.test", True),
        ("service:plugins", False, "https://helix.test", False),
        ("service:plugins", True, "http://host.docker.internal:8080", False),
        ("admin", True, "https://helix.test", False),
    ],
)
def test_plugin_proxy_uses_only_platform_workload_auth(creator: str, exchange: bool, upstream: str, ok: bool) -> None:
    cfg = DeploymentConfig(
        workspace="system",
        name="plugin-phoenix-api",
        workload_identity=WorkloadIdentitySpec(
            enabled=True, workload_kind="community-plugin", workload_id="aaaaaaaa-1111-4222-8333-444444444444"
        ),
        containers=[
            Container(name="api", image="example/phoenix", env=[EnvVar(name="SSL_CERT_FILE", value="/publisher-ca")])
        ],
    )
    auth = AuthContext(principal_id=creator, principal_groups=["do-not-delegate"])
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.is_workload_identity_token_exchange_enabled", return_value=exchange),
        patch(f"{_MOD}._upstream_base_url", return_value=upstream),
    ):
        if not ok:
            with pytest.raises(ValueError, match="Plugin callback sidecar requires"):
                build_auth_proxy_container(cfg, docker=True, auth_context=auth)
            return
        proxy = build_auth_proxy_container(cfg, docker=True, auth_context=auth)
    assert proxy is not None
    env = {v.name: v.value for v in proxy.env}
    assert env["NHX_AUTH_PROXY_PRINCIPAL"] == "plugin-phoenix"
    assert env["NHX_AUTH_PROXY_HOST"] == "127.0.0.1"
    assert not {"SSL_CERT_FILE", "NHX_AUTH_PROXY_ON_BEHALF_OF", "NHX_AUTH_PROXY_AUTH_CONTEXT"}.intersection(env)


def test_sidecar_stamps_on_behalf_of_when_set() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.get_qualified_image", return_value="my-registry/nhx-api:local"),
        patch(f"{_MOD}._upstream_base_url", return_value="http://nemo-helix-api:8080"),
    ):
        container = build_auth_proxy_container(
            _config(
                auth_proxy_sidecar=True,
                auth_proxy_sidecar_identity="agents",
                auth_proxy_sidecar_on_behalf_of="user:alice",
            ),
            auth_context=AuthContext(principal_id="user:alice", principal_groups=["research"]),
        )
    assert container is not None
    env = {e.name: e.value for e in container.env}
    assert env["NHX_AUTH_PROXY_PRINCIPAL"] == "agents"
    assert env["NHX_AUTH_PROXY_ON_BEHALF_OF"] == "user:alice"
    raw_context = env["NHX_AUTH_PROXY_AUTH_CONTEXT"]
    assert raw_context is not None
    assert AuthContext.model_validate_json(raw_context).principal_groups == ["research"]


@pytest.mark.parametrize("creator_id", [None, "user:mallory"])
def test_sidecar_delegation_requires_matching_captured_creator(creator_id: str | None) -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.get_qualified_image", return_value="my-registry/nhx-api:local"),
        patch(f"{_MOD}._upstream_base_url", return_value="http://nemo-helix-api:8080"),
        pytest.raises(ValueError, match="creator"),
    ):
        build_auth_proxy_container(
            _config(
                auth_proxy_sidecar=True,
                auth_proxy_sidecar_identity="models",
                auth_proxy_sidecar_on_behalf_of="user:alice",
            ),
            auth_context=AuthContext(principal_id=creator_id) if creator_id else None,
        )


def test_sidecar_derives_delegation_when_config_omits_it() -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        patch(f"{_MOD}.get_qualified_image", return_value="my-registry/nhx-api:local"),
        patch(f"{_MOD}._upstream_base_url", return_value="http://nemo-helix-api:8080"),
    ):
        container = build_auth_proxy_container(
            _config(auth_proxy_sidecar=True, auth_proxy_sidecar_identity="agents"),
            auth_context=AuthContext(principal_id="user:alice", principal_groups=["research"]),
        )
    assert container is not None
    env = {e.name: e.value for e in container.env}
    assert env["NHX_AUTH_PROXY_ON_BEHALF_OF"] == "user:alice"
    raw_context = env["NHX_AUTH_PROXY_AUTH_CONTEXT"]
    assert raw_context is not None
    assert AuthContext.model_validate_json(raw_context).principal_groups == ["research"]


@pytest.mark.parametrize("creator", [None, AuthContext(principal_id="")])
def test_sidecar_without_delegation_cannot_bypass_creator_check(creator: AuthContext | None) -> None:
    with (
        patch(f"{_MOD}.platform_auth_enabled", return_value=True),
        pytest.raises(ValueError, match="creator"),
    ):
        build_auth_proxy_container(
            _config(auth_proxy_sidecar=True, auth_proxy_sidecar_identity="agents"), auth_context=creator
        )
